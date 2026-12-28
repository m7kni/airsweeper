"""Choose shared harvest channels from a fresh scan or a saved catalogue. Never queue work."""

import argparse
import json
import math
import os
import sqlite3
import sys
from contextlib import closing
from itertools import groupby
from pathlib import Path

from airsweeper.catalogue import start_utc
from airsweeper.channel import channel_rate
from airsweeper.examine import Examiner
from airsweeper.sigmf import Reader, RecordingError, meta_path, read_meta
from airsweeper.storage import Folder
from airsweeper.taxonomy import load

from . import parse, readers
from .decode import EXTRA, reader_minimum_rate, registry
from .leases import PlanError
from .stream import Tuning

_FAILED = "scan reported detector errors, check the decoders and scan again"


def _inputs(source):
    if source.is_dir():
        for path in sorted(source.rglob("*.sigmf-meta")):
            yield path, None
        return

    folder = Folder(source.parent).recordings
    with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as db:
        rows = db.execute("""
            SELECT r.name,r.state,r.centre_hz,r.rate_hz,r.start,r.seconds,
                   a.errors,o.type,o.centre_hz,o.high_hz-o.low_hz,o.inside
            FROM recording r LEFT JOIN analysis a ON a.recording=r.id
            LEFT JOIN observation o ON o.recording=r.id
            ORDER BY r.name,o.id
        """)
        for identity, group in groupby(rows, lambda row: row[:7]):
            name = identity[0]
            if not name or Path(name).name != name:
                raise ValueError("invalid recording name")
            findings = [row[7:] for row in group if row[8] is not None]
            yield meta_path(folder, name), (identity, findings)


def _observations(reader, saved):
    meta = reader.meta
    if saved is not None:
        (_, state, centre, rate, start, seconds, errors), findings = saved
        if state != "done" or errors is None:
            raise PlanError("no completed scan")
        # The catalogue keeps a scan whose detectors failed. Its gaps are not silence.
        if json.loads(errors):
            raise PlanError(_FAILED)
        scanned_at = start_utc(start)
        if scanned_at is None or (centre, rate, scanned_at, seconds) != (
            meta.centre_hz,
            meta.rate_hz,
            start_utc(meta.start),
            meta.seconds,
        ):
            raise PlanError("scan no longer matches recording")
        return findings
    result = Examiner(reader, serial=True).run()
    if result.errors:
        raise PlanError(_FAILED)
    return [
        (o.named.type, o.candidate.centre_hz, o.candidate.width_hz, o.inside)
        for o in result.observations
    ]


def _channels(meta, findings, mapping, selected, extra, note):
    known = load()
    choices = {}
    for number, (kind, hz, width, inside) in enumerate(findings, 1):
        label = f"observation {number}"
        if inside:
            note(f"{label} inside a wider signal")
            continue
        if kind not in known:
            note(f"{label} unknown signal type")
            continue
        if known[kind].kind != "signal":
            note(f"{label} {known[kind].kind}")
            continue
        if not mapping.get(kind):
            note(f"{label} no channel reader for {kind}")
            continue
        if hz <= 0 or width <= 0 or not Tuning(hz, width).covered(meta):
            note(f"{label} outside usable recording")
            continue
        for name in mapping[kind]:
            if selected and name not in selected:
                note(f"{label} filtered out {name}")
                continue
            # The ordinary harvest accepts one width per centre and reader.
            key = hz, name
            chosen_width = width
            if name in {"packet-pocsag", "packet-flex", "packet-dmr", "packet-dcs"}:
                chosen_width = min(width, 25000)
            if name in {"gen2-query", "packet-dme"} and meta.rate_hz < 2_000_000:
                note(f"{label} {name} needs at least 2 MS/s")
                continue
            if key in choices:
                note(f"{label} duplicate {name}, keeping the wider channel")
                chosen_width = max(chosen_width, choices[key][0])
            choices[key] = chosen_width, None

    for request in extra:
        tune = request.tuning
        if not tune.covered(meta):
            note(f"manual {request.decoder} outside usable recording")
            continue
        key = tune.centre, request.decoder
        if key in choices:
            note(f"manual {request.decoder} replaces the scan width")
        choices[key] = tune.width, request.reason
    return [
        f"{hz}:{width}:{name}" + (f":{reason}" if reason else "")
        for (hz, name), (width, reason) in sorted(choices.items())
    ]


def _entry(path, meta, channels):
    rates = {}
    for request in parse(channels):
        tune = request.tuning
        minimum = reader_minimum_rate(request.decoder, meta.rate_hz)
        rate = channel_rate(max(tune.width, minimum // 2), meta.rate_hz)
        rates[tune] = max(rate, rates.get(tune, 0))
    if sum(rates.values()) > 64_000_000:
        raise PlanError("too many simultaneous channels, narrow the selection with --reader")
    # One second of input and two complex64 copies of each channel window.
    samples = sum(
        rate * min(meta.seconds, 60 if rate <= 50000 else 4 if rate <= 250000 else 2)
        for rate in rates.values()
    )
    return {
        "metadata": str(path),
        "channels": channels,
        "seconds": meta.seconds,
        "memory_mib": 512 + math.ceil((8 * meta.rate_hz + 16 * samples) / 2**20),
        "cost": meta.seconds * len(channels),
    }


def _plan(source, selected, extra, detectors_only):
    mapping = readers.selection(detectors_only)
    for ordinal, (path, saved) in enumerate(_inputs(source), 1):

        def note(reason, ordinal=ordinal):
            print(f"Recording {ordinal}: {reason}", file=sys.stderr)

        try:
            meta = read_meta(path)
            if meta.file.endswith(".zst") and not meta.frames:
                note("unindexed compressed input, export a SigMF pair before scanning")
                continue
            if meta.removed or meta.samples <= 0:
                note("removed or empty")
                continue
            if meta.rate_hz % 1000 or meta.rate_hz > 50_000_000:
                note("need whole kS/s up to 50 MS/s")
                continue
            if (
                not meta.frames
                and (path.parent / meta.file).stat().st_size != meta.samples * meta.sample_bytes
            ):
                note("sample length differs from the metadata")
                continue
            with Reader(path.parent, meta) as reader:
                findings = _observations(reader, saved)
            channels = _channels(meta, findings, mapping, selected, extra, note)
            if not channels:
                note("no eligible channels")
                continue
            yield _entry(path, meta, channels)
        except PlanError as error:
            note(str(error))
        except RecordingError, OSError, ValueError, TypeError, IndexError, OverflowError:
            note("missing or invalid recording")


def main(argv) -> int:
    """Print a private plan or create a new owner-only file."""
    parser = argparse.ArgumentParser(prog="airsweeper cluster-plan", description=__doc__)
    parser.add_argument(
        "source", type=Path, help="SigMF folder to scan, or an existing catalogue.db"
    )
    parser.add_argument("--output", type=Path, help="new private file (default: standard output)")
    parser.add_argument(
        "--reader", action="append", default=[], help="keep this reader or detector (repeatable)"
    )
    parser.add_argument(
        "--detectors-only",
        action="store_true",
        help="select only the original channel detectors from the scan",
    )
    parser.add_argument(
        "--channel",
        action="append",
        default=[],
        help="add or override HZ:WIDTH:DETECTOR for every covered recording (repeatable)",
    )
    args = parser.parse_args(argv)
    if set(args.reader) - registry().keys() - EXTRA:
        parser.error("unknown channel reader in --reader")
    try:
        extra = parse(args.channel)
    except ValueError as error:
        parser.error(str(error))
    print(
        "Estimates: 1 processing second per channel-second. Memory: 512 MiB per worker "
        "plus one second of input and two channel windows per tuning, all complex64.",
        file=sys.stderr,
    )
    try:
        rows = sorted(
            _plan(args.source.absolute(), args.reader, extra, args.detectors_only),
            key=lambda row: row["metadata"],
        )
    except sqlite3.Error, OSError, ValueError, TypeError:
        print(
            "Cannot read source. Give a SigMF folder or an airsweeper catalogue.", file=sys.stderr
        )
        return 1
    if not rows:
        print("No work. Check the input or add a covered --channel.", file=sys.stderr)
        return 1
    names = {channel.split(":")[2] for row in rows for channel in row["channels"]}
    for name, program, installed in readers.tools(names):
        availability = "installed" if installed else "missing"
        print(f"{name} needs {program} ({availability} on this machine)", file=sys.stderr)
    text = "".join(json.dumps(row, separators=(",", ":"), allow_nan=False) + "\n" for row in rows)
    if args.output is None:
        sys.stdout.write(text)
    else:
        try:
            with open(args.output, "xb", opener=lambda p, flags: os.open(p, flags, 0o600)) as out:
                out.write(text.encode())
        except FileExistsError:
            print("Output exists. Choose a new plan file.", file=sys.stderr)
            return 1
        except OSError:
            print("Cannot write plan. Check permissions and free space.", file=sys.stderr)
            return 1
    return 0
