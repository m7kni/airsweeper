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
from airsweeper.examine import Examiner
from airsweeper.sigmf import Reader, RecordingError, meta_path, read_meta
from airsweeper.storage import Folder
from airsweeper.taxonomy import load

from . import amateur, parse, plan_rules, readers, satellite
from .decode import EXTRA, channel_passes, registry
from .leases import PlanError
from .stream import Tuning, busy_bank, window_seconds

_FAILED = "scan reported detector errors, check the decoders and scan again"
_CRASHED = "scan finished without a detector that crashed, analyse the recording again"


def _inputs(source):
    if source.is_dir():
        for path in sorted(source.rglob("*.sigmf-meta")):
            yield path, None
        return

    folder = Folder(source.parent).recordings
    with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as db:
        rows = db.execute("""
            SELECT r.name,r.state,r.centre_hz,r.rate_hz,r.start,r.seconds,
                   a.errors,a.turned_off,o.type,o.centre_hz,o.high_hz-o.low_hz,o.inside,
                   (SELECT json_group_array(DISTINCT json_extract(e.facts,'$.protocol'))
                    FROM evidence e WHERE e.observation=o.id AND e.detector='sensors'
                        AND json_type(e.facts,'$.protocol')='text'),
                   o.type='pocsag' AND EXISTS (
                     SELECT 1 FROM evidence e WHERE e.observation=o.id
                       AND e.detector='pocsag' AND e.type='pocsag'
                       AND CASE WHEN json_valid(e.facts) THEN json_extract(e.facts,'$.rate') END=512
                   )
            FROM recording r LEFT JOIN analysis a ON a.recording=r.id
            LEFT JOIN observation o ON o.recording=r.id
            ORDER BY r.name,o.id
        """)
        for identity, group in groupby(rows, lambda row: row[:8]):
            name = identity[0]
            if not name or Path(name).name != name:
                raise ValueError("invalid recording name")
            findings = [row[8:] for row in group if row[9] is not None]
            yield (
                meta_path(folder, name),
                (
                    identity,
                    [
                        (kind, hz, width, inside, set(json.loads(models)), batch512)
                        for kind, hz, width, inside, models, batch512 in findings
                    ],
                ),
            )


def _observations(reader, saved, *, step=lambda _: None):
    meta = reader.meta
    if saved is not None:
        (_, state, centre, rate, start, seconds, errors, turned_off), findings = saved
        if state != "done" or errors is None:
            raise PlanError("no completed scan")
        # The catalogue keeps a scan whose detectors failed. Its gaps are not silence.
        if json.loads(errors):
            raise PlanError(_FAILED)
        if json.loads(turned_off):
            raise PlanError(_CRASHED)
        scanned_at = start_utc(start)
        if scanned_at is None or (centre, rate, scanned_at, seconds) != (
            meta.centre_hz,
            meta.rate_hz,
            start_utc(meta.start),
            meta.seconds,
        ):
            raise PlanError("scan no longer matches recording")
        return findings
    result = Examiner(reader, serial=True, step=step).run()
    if result.errors:
        raise PlanError(_FAILED)
    return [
        (
            o.named.type,
            o.candidate.centre_hz,
            o.candidate.width_hz,
            o.inside,
            {
                model
                for f in o.findings
                if f.detector == "sensors"
                and f.evidence
                and isinstance(model := f.evidence.facts.get("protocol"), str)
            },
            o.named.type == "pocsag"
            and any(
                f.detector == "pocsag"
                and (e := f.evidence) is not None
                and e.type == "pocsag"
                and e.facts.get("rate") == 512
                for f in o.findings
            ),
        )
        for o in result.observations
    ]


def _channels(meta, findings, mapping, selected, extra, note, rules=(), *, detectors_only=False):
    known = load()
    choices = {}
    for number, (kind, hz, width, inside, protocols, _batch512) in enumerate(findings, 1):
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
            if (
                name == "iridium"
                and kind == "iridium"
                and not detectors_only
                and not (selected and name in selected)
            ):
                continue
            if not readers.matches_model(name, protocols):
                continue
            if selected and name not in selected:
                note(f"{label} filtered out {name}")
                continue
            minimum = plan_rules.finding_minimum(name)
            if meta.rate_hz < minimum:
                note(f"{label} {name} needs at least {minimum / 1e6:g} MS/s")
                continue
            if name == "packet-enocean" and meta.rate_hz < 250_000:
                note(f"{label} {name} needs at least 250 kS/s")
                continue
            if name == "packet-iridium":
                # One whole-band read per recording, not one narrow job per burst.
                whole = Tuning(meta.centre_hz, meta.usable_hz or meta.rate_hz)
                key = whole.centre, name
                if key not in choices:
                    choices[key] = whole.width, None
                    note(f"allocation: added {whole.centre}:{whole.width}:{name}")
                continue
            chosen_width = (
                min(width, 25000)
                if name
                in {
                    "packet-pocsag",
                    "packet-pocsag-512-batch",
                    "packet-flex",
                    "packet-dmr",
                    "packet-dcs",
                }
                else width
            )
            # A scan can show only the carrier. Widen only within the usable capture.
            minimum_width = {
                "packet-enocean": 200_000,
                "packet-eurochron": 24_000,
                "listen-fm-signalling": 12_500,
            }.get(name, 0)
            tunings = [
                tune
                for tune in plan_rules.finding_tunings(
                    kind, name, hz, max(chosen_width, minimum_width)
                )
                if tune.covered(meta)
            ]
            if not tunings:
                if name != "dvbt-tps":
                    note(f"{label} {name} needs a wider usable passband")
                    continue
                # TPS can still read a checked fragment from a wide enough input.
                tunings = [Tuning(hz, width)]
            allowance = (
                satellite.DOPPLER_HZ.get(name.removeprefix("packet-"), 0)
                if name.startswith("packet-")
                else 0
            )
            if allowance:
                usable = meta.usable_hz or meta.rate_hz
                tunings = [
                    Tuning(
                        tune.centre,
                        min(
                            tune.width + 2 * allowance,
                            usable - 2 * abs(tune.centre - meta.centre_hz),
                        ),
                    )
                    for tune in tunings
                ]
            for tune in tunings:
                # The ordinary harvest accepts one width per centre and reader.
                key = tune.centre, name
                previous = choices.get(key)
                if previous is not None:
                    note(f"{label} duplicate {name}, keeping the wider channel")
                choices[key] = max(tune.width, previous[0] if previous else 0), None

    if not detectors_only:
        plan_rules.add_native(meta, selected, choices, note)
    plan_rules.add(rules, meta, choices, note)
    for request in extra:
        tune = request.tuning
        label = f"manual {tune.centre}:{tune.width}:{request.decoder}"
        if not tune.covered(meta):
            note(f"{label} outside usable recording")
            continue
        key = tune.centre, request.decoder
        note(f"{label} replaces the selected channel" if key in choices else f"{label} added")
        choices[key] = tune.width, request.reason
    plan_rules.exclude(rules, choices, note)
    return [
        f"{hz}:{width}:{name}" + (f":{reason}" if reason else "")
        for (hz, name), (width, reason) in sorted(choices.items())
    ]


def _entry(path, meta, channels):
    try:
        requests = parse(channels)
        groups = channel_passes(requests, meta.rate_hz)
    except RecordingError as error:
        raise PlanError(str(error)) from error
    faxes = {req.tuning for req in requests if req.decoder == "listen-wefax"}

    # Charge the largest resident pass, including its half-second guard.
    def samples_in(group):
        busy = busy_bank(group)
        bank = sum(
            rate * min(meta.seconds, window_seconds(rate, busy) + 0.5) for rate in group.values()
        )
        # The phase probe and real reader keep short histories per fax tuning.
        # Only one chart at a time needs a contiguous context and resampled copy.
        rates = [group[tune] for tune in faxes & group.keys()]
        if not rates:
            return bank
        history = 2 * min(meta.seconds, amateur.FAX_HISTORY) * sum(rates)
        context = max(
            rate
            * min(
                meta.seconds,
                amateur.FAX_HISTORY + amateur.FAX_AHEAD + window_seconds(rate, busy),
            )
            for rate in rates
        )
        return bank + (history + 3 * context) / 2

    samples = max(map(samples_in, groups))
    return {
        "metadata": str(path),
        "channels": channels,
        "seconds": meta.seconds,
        "memory_mib": 512 + math.ceil((8 * meta.rate_hz + 16 * samples) / 2**20),
        "passes": len(groups),
        "cost": meta.seconds * (len(channels) + len(groups) - 1),
    }


def _pending(path, meta, policy):
    # One real-time channel until scans of this 10 MHz band give a better estimate.
    return {
        "metadata": str(path),
        "discovery": policy,
        "band": meta.centre_hz // 10_000_000,
        "rate_hz": meta.rate_hz,
        "fetch_bytes": (path.parent / meta.file).stat().st_size,
        "seconds": meta.seconds,
        "memory_mib": 512 + math.ceil(8 * meta.rate_hz / 2**20),
        "cost": meta.seconds * (meta.rate_hz / 1_000_000 + 1),
    }


def discover(row, *, step=lambda _: None):
    """Apply the frozen selection to one staged recording, never treating errors as silence."""
    path = Path(row["metadata"])
    meta = read_meta(path)
    policy = row["discovery"]
    expected = _pending(path, meta, policy)
    if meta.removed or any(
        row[key] != expected[key] for key in ("rate_hz", "band", "seconds", "fetch_bytes")
    ):
        raise PlanError("recording changed after planning")
    with Reader(path.parent, meta) as reader:
        findings = _observations(reader, None, step=step)
    channels = _channels(
        meta,
        findings,
        readers.selection(policy["detectors_only"]),
        policy["readers"],
        parse(policy["channels"]),
        lambda reason: None,
        detectors_only=policy["detectors_only"],
    )
    return _entry(path, meta, channels) if channels else {}


def _plan(source, selected, extra, detectors_only, policy=None, *, rules=None):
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
            if policy is not None:
                yield _pending(path, meta, policy)
                continue
            with Reader(path.parent, meta) as reader:
                findings = _observations(reader, saved)
            channels = _channels(
                meta,
                findings,
                mapping,
                selected,
                extra,
                note,
                rules or (),
                detectors_only=detectors_only,
            )
            if not channels:
                note("no eligible channels")
                continue
            entry = _entry(path, meta, channels)
            if rules is not None:
                entry["rules"] = rules
            yield entry
        except plan_rules.RuleError as error:
            raise plan_rules.RuleError(f"Recording {ordinal}: {error}") from error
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
    output = parser.add_mutually_exclusive_group()
    output.add_argument("--output", type=Path, help="new private file (default: standard output)")
    output.add_argument(
        "--dry-run", action="store_true", help="explain choices without saving a plan"
    )
    parser.add_argument("--rules", type=Path, help="TOML channel rules to apply to the scan")
    parser.add_argument(
        "--reader",
        action="append",
        default=[],
        help="keep this reader or detector, trying covered native allocations (repeatable)",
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
    parser.add_argument(
        "--defer-scan",
        action="store_true",
        help="queue discovery on workers instead of scanning a SigMF folder now",
    )
    args = parser.parse_args(argv)
    policy = None
    if args.defer_scan:
        if args.rules is not None or args.dry_run:
            parser.error("--defer-scan cannot be used with --rules or --dry-run")
        if not args.source.is_dir():
            parser.error("--defer-scan needs a SigMF folder")
        policy = {
            "readers": args.reader,
            "channels": args.channel,
            "detectors_only": args.detectors_only,
        }
    if set(args.reader) - registry().keys() - EXTRA:
        parser.error("unknown channel reader in --reader")
    try:
        extra = parse(args.channel)
        rules = plan_rules.read(args.rules) if args.rules is not None else None
    except ValueError as error:
        parser.error(str(error))
    if policy is not None:
        print(
            "Discovery: 1 second per million samples plus a read estimate starting at "
            "1 channel. Check required programs on the workers before starting.",
            file=sys.stderr,
        )
    print(
        "Estimates: 1 processing second per channel-second plus real time for each extra pass. "
        "Memory: 512 MiB per worker plus one second of input and two channel windows per tuning "
        "in the largest pass, all complex64. Weather fax also reserves its chart context.",
        file=sys.stderr,
    )
    try:
        rows = sorted(
            _plan(
                args.source.absolute(), args.reader, extra, args.detectors_only, policy, rules=rules
            ),
            key=lambda row: row["metadata"],
        )
    except plan_rules.RuleError as error:
        print(str(error), file=sys.stderr)
        return 1
    except sqlite3.Error, OSError, ValueError, TypeError:
        print(
            "Cannot read source. Give a SigMF folder or an airsweeper catalogue.", file=sys.stderr
        )
        return 1
    if not rows:
        print("No work. Check the input, rules or covered --channel options.", file=sys.stderr)
        return 1
    names = {channel.split(":")[2] for row in rows for channel in row.get("channels", [])}
    for name, program, installed in readers.tools(names):
        availability = "installed" if installed else "missing"
        print(f"{name} needs {program} ({availability} on this machine)", file=sys.stderr)
    if args.dry_run:
        channels = sum(len(row["channels"]) for row in rows)
        print(
            f"Dry run: {len(rows)} recording(s), {channels} channels. No plan written.",
            file=sys.stderr,
        )
        return 0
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
