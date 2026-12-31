"""Plan satellite passes, record a reviewed selection, or attach it to existing IQ."""

import argparse
import json
import os
import shutil
import sys
import time
from collections.abc import Sequence
from contextlib import closing
from dataclasses import asdict, replace
from datetime import UTC, datetime
from math import ceil, floor, isfinite
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory
from typing import cast

from airsweeper import sigmf
from airsweeper.config import Radio, load
from airsweeper.harvest.satellite import RATES
from airsweeper.harvest.stream import Tuning
from airsweeper.reductions import GAIN_ERROR, Reductions, configured
from airsweeper.satellite_passes import (
    DAY,
    MAX_CATALOGUE_SIZE,
    Downlink,
    Pass,
    PassError,
    Station,
    fetch_tle,
    load_tle,
    predict,
    utc_seconds,
    utc_text,
)
from airsweeper.sources import Locked, lock, open_source
from airsweeper.sources.base import RadioInfo, Source, SourceError

ARM_SECONDS = 2


def _json(path: Path) -> dict:
    value = json.loads(path.read_bytes())
    if not isinstance(value, dict):
        raise PassError("expected a JSON object")
    return value


def _save(path: Path, value: dict) -> None:
    with NamedTemporaryFile(dir=path.parent, mode="w", encoding="utf-8", delete=False) as out:
        draft = Path(out.name)
        try:
            json.dump(value, out, allow_nan=False)
            out.write("\n")
            out.flush()
            os.fsync(out.fileno())
            draft.replace(path)
        finally:
            draft.unlink(missing_ok=True)
    sigmf.sync_folder(path.parent)


def _preview(index: int, event: Pass) -> None:
    print(
        f"{index}: catalogue {event.downlink.norad} {utc_text(event.start)} to {utc_text(event.end)} {event.channel}"
    )


def _plan(args: argparse.Namespace) -> None:
    if len(args.downlink) > MAX_CATALOGUE_SIZE:
        raise PassError("choose up to 32 downlinks")
    if args.output.resolve() in (args.cache.resolve(), args.station.resolve()):
        raise PassError("choose a separate output path for the plan")
    links = []
    for raw in args.downlink:
        norad, hz, width, mode = raw.split(":")
        links.append(Downlink(int(norad), int(hz), int(width), mode))
    cache = _json(args.cache)
    if cache.get("version") != 1 or not isinstance(cache.get("elements"), dict):
        raise PassError("unsupported orbit cache")
    # Never print or pass the station to a writer, recorder, or fetcher.
    try:
        position = _json(args.station)
        station = Station(*(float(position[key]) for key in ("latitude", "longitude", "height_m")))
    except OSError, ValueError, TypeError, KeyError, OverflowError:
        raise PassError("invalid station file; check latitude, longitude and height_m") from None
    events = predict(
        cache["elements"],
        station,
        links,
        ceil(utc_seconds(args.start)),
        floor(utc_seconds(args.end)),
        args.minimum,
    )
    _save(args.output, {"version": 1, "passes": [asdict(event) for event in events]})
    for index, event in enumerate(events, 1):
        _preview(index, event)
    print(f"{len(events)} planned passes")


def _selected(path: Path, indices: list[int]) -> list[tuple[int, Pass]]:
    plan = _json(path)
    if plan.get("version") != 1 or not isinstance(plan.get("passes"), list):
        raise PassError("unsupported pass plan")
    rows = plan["passes"]
    chosen = []
    for index in dict.fromkeys(indices):
        if not 1 <= index <= len(rows):
            raise PassError("selection does not name a pass in the plan")
        row = rows[index - 1]
        chosen.append(
            (index, Pass(Downlink(**row["downlink"]), row["start"], row["end"], row["doppler_hz"]))
        )
    return sorted(chosen, key=lambda item: (item[1].start, item[0]))


def _attach(path: Path, selected: list[tuple[int, Pass]]) -> None:
    if path.is_symlink() or path.suffix != ".sigmf-meta":
        raise PassError("choose a local SigMF metadata file")
    document = _json(path)
    meta = sigmf.read_meta(path, sequential=True)
    capture = document["captures"][0]
    if (
        meta.removed
        or not (path.parent / meta.file).is_file()
        or capture.get("core:sample_start") != 0
        or not capture.get("core:datetime")
        or meta.gaps
        or meta.dropped
        or meta.samples <= 0
    ):
        raise PassError(
            "attachment needs a dated recording with samples and no known gaps or losses"
        )
    start = utc_seconds(meta.start)
    info = document["global"]
    links = info.setdefault("airsweeper:passes", [])
    extensions = info.setdefault("core:extensions", [])
    if not isinstance(links, list) or not isinstance(extensions, list):
        raise PassError("invalid SigMF pass metadata")
    changed = not any(entry.get("name") == "airsweeper" for entry in extensions)
    if changed:
        extensions.append({"name": "airsweeper", "version": "1.0.0", "optional": True})
    for _, event in selected:
        if (
            not Tuning(event.downlink.hz, event.width).covered(meta)
            or meta.rate_hz < RATES[event.downlink.mode]
        ):
            raise PassError(
                "recording does not cover the pass frequency, bandwidth and sample rate"
            )
        link = event.link(start, meta.samples // meta.rate_hz)
        if link not in links:
            links.append(link)
            changed = True
    if changed:
        _save(path, document)
    print(f"attached {len(selected)} selected passes")


def _wait(until: float) -> None:
    while (left := until - time.time()) > 0:
        time.sleep(min(left, 1))


def _rate(info: RadioInfo, radio: Radio, event: Pass) -> int:
    centre = event.downlink.hz
    if not (
        max(info.low_hz, radio.low_hz) <= centre <= min(info.high_hz, radio.high_hz or info.high_hz)
    ):
        return 0
    return min(
        (
            rate
            for rate in info.rates
            if RATES[event.downlink.mode] <= rate <= 50_000_000
            and not rate % 1000
            and (not radio.rate_hz or radio.rate_hz == rate)
            and event.width <= info.usable_hz(rate)
        ),
        default=0,
    )


def _overbooked(held: lock.Live, end: int, *, simulate: bool) -> bool:
    until = (time.time() if simulate else end) + lock.RELEASE_S
    return any(at <= until for at in lock.claims(held.key))


def _available(radio: Radio, end: int, *, simulate: bool) -> Locked:
    # The ordinary live lock excludes both live holders and due plans without displacing anyone.
    held = lock.Live(radio)
    try:
        if _overbooked(held, end, simulate=simulate):
            raise lock.Busy("another recording is planned during this pass")
    except OSError, SourceError:
        held.close()
        raise
    return open_source(radio, live=held)  # now owns the lock, also on failure


def _capture(
    folder: Path,
    source: Source,
    info: RadioInfo,
    radio: Radio,
    event: Pass,
    rate: int,
    *,
    simulate: bool,
) -> str:
    duration = event.end - (event.start if simulate else max(time.time(), event.start))
    if duration < 1:
        raise PassError("pass ended before capture could start")
    wanted = round(rate * duration)
    sample_bytes = 2 * sigmf.DTYPES[info.format].itemsize
    if wanted * sample_bytes > shutil.disk_usage(folder).free:
        raise PassError("insufficient free space for the pass")
    if radio.driver == "sdrplay":
        if radio.gain != "auto":
            raise PassError(GAIN_ERROR)
        gain = configured(radio.gains, agc=bool(radio.agc))
    else:
        gain = float(radio.gain) if radio.gain != "auto" else info.gains[len(info.gains) // 2]
        if not isfinite(gain):
            raise PassError("invalid radio gain")
    with TemporaryDirectory(dir=folder) as stage:
        base = Path(stage)
        draft = base / "samples.part"
        if isinstance(gain, Reductions):
            got = cast(Locked, source).capture(event.downlink.hz, rate, duration, gain, draft)
            fallback = None
        else:
            got = source.capture(event.downlink.hz, rate, duration, gain, draft)
            fallback = gain
        start = datetime.fromtimestamp(event.start, UTC) if simulate else got.start
        if got.gaps or got.dropped:
            raise PassError("capture had known sample loss; no pass recording was published")
        if got.samples != wanted:
            raise PassError("capture did not return the requested sample count")
        if draft.stat().st_size != got.samples * sample_bytes:
            raise PassError("capture byte count did not match the sample count")
        links = [event.link(start.timestamp(), got.samples // rate)]
        name = sigmf.recording_name(start, event.downlink.hz, radio.label)
        meta = sigmf.Meta(
            name,
            info.format,
            rate,
            event.downlink.hz,
            got.samples,
            start.isoformat(),
            f"{name}.sigmf-data",
            radio=radio.label,
            usable_hz=int(info.usable_hz(rate)),
            gain=got.gain if got.gain is not None else fallback,
            rf_chain=got.rf_chain if isinstance(gain, Reductions) else None,
            dropped=got.dropped,
            synthetic=simulate,
            driver="" if simulate else radio.driver,
            full_scale=info.full_scale,
        )
        sigmf.write_meta(
            base, meta, previous={"global": {"airsweeper:passes": links}, "captures": []}
        )
        draft.chmod(0o600)
        with draft.open("rb") as handle:
            os.fsync(handle.fileno())
        dataset = folder / meta.file
        os.link(draft, dataset)
        try:
            # The sidecar is the publication marker, so make the dataset durable first.
            sigmf.sync_folder(folder)
            sidecar = sigmf.meta_path(base, name)
            os.link(sidecar, folder / sidecar.name)
        except OSError:
            dataset.unlink()
            raise
        sigmf.sync_folder(folder)
    return sidecar.name


def _record_one(folder: Path, radios: Sequence[Radio], event: Pass, *, simulate: bool) -> str:
    if not simulate:
        if event.end <= time.time():
            raise PassError("pass has ended")
        _wait(event.start - ARM_SECONDS)
    busy = unavailable = 0
    for radio in radios:
        try:
            opened = _available(radio, event.end, simulate=simulate)
        except lock.Refused:
            busy += 1
            continue
        except SourceError, OSError:
            unavailable += 1
            continue
        with closing(opened) as source:
            try:
                info = source.describe()
            except SourceError, OSError:
                unavailable += 1
                continue
            if rate := _rate(info, radio, event):
                if not simulate:
                    _wait(event.start)
                if isinstance(source.held, lock.Live) and _overbooked(
                    source.held, event.end, simulate=simulate
                ):
                    busy += 1
                    continue
                return _capture(folder, source, info, radio, event, rate, simulate=simulate)
    raise PassError(f"no suitable radio ({busy} busy or reserved, {unavailable} unavailable)")


def _record(args: argparse.Namespace, selected: list[tuple[int, Pass]]) -> int:
    radios = load(args.radios).radios
    if args.simulate:
        radios = tuple(
            replace(radio, bias_t=None) for radio in radios if radio.driver == "synthetic"
        )
    else:
        # Airspy honours the explicit off setting; HydraSDR switches RF bias off on open.
        # Do not open a driver whose power-off behaviour is not established here.
        radios = tuple(
            replace(radio, bias_t=False if radio.driver == "airspy" else None)
            for radio in radios
            if radio.driver == "hydrasdr" or (radio.driver == "airspy" and radio.serial)
        )
        if any(event.start > time.time() + DAY for _, event in selected):
            raise PassError("choose passes that start within the next 24 hours")
    if not radios:
        raise PassError(
            "no configured synthetic radio"
            if args.simulate
            else "configure Airspy with a serial or HydraSDR for receive-only capture with antenna power off"
        )
    args.output.mkdir(mode=0o700, parents=True, exist_ok=True)
    previous_end = float("-inf")
    failed = 0
    for index, event in selected:
        try:
            if event.start < previous_end:
                raise PassError(
                    "overlaps a selected pass already recorded; this runner records one pass at a time"
                )
            filename = _record_one(args.output, radios, event, simulate=args.simulate)
        except PassError as error:
            print(f"{index}: skipped: {error}", file=sys.stderr)
            failed += 1
        except SourceError, OSError:
            print(f"{index}: capture failed", file=sys.stderr)
            failed += 1
        else:
            print(f"{index}: recorded {filename}; harvest channel {event.channel}")
            previous_end = event.end
    return int(failed > 0)


def main(argv: Sequence[str] | None = None) -> int:
    """Run the dedicated satellite pass commands without starting the root CLI or telemetry."""
    parser = argparse.ArgumentParser(prog="python -m airsweeper.satellite_passes_cli")
    commands = parser.add_subparsers(dest="command", required=True)
    cache = commands.add_parser("cache", help="date and store orbit elements")
    cache.add_argument("--output", type=Path, required=True)
    source = cache.add_mutually_exclusive_group(required=True)
    source.add_argument("--tle", type=Path, help="read local two-line elements")
    source.add_argument(
        "--fetch",
        type=int,
        nargs="+",
        metavar="NORAD",
        help="request public elements from CelesTrak",
    )
    plan = commands.add_parser("plan", help="predict passes without opening a radio")
    for option in ("cache", "station", "output"):
        plan.add_argument(f"--{option}", type=Path, required=True)
    plan.add_argument("--downlink", action="append", metavar="NORAD:HZ:WIDTH:MODE", required=True)
    plan.add_argument("--start", required=True, help="ISO time with a UTC offset")
    plan.add_argument("--end", required=True, help="ISO time with a UTC offset")
    plan.add_argument("--minimum", type=float, default=10, help="minimum elevation in degrees")
    record = commands.add_parser("record", help="record selected passes from a reviewed plan")
    record.add_argument("--radios", type=Path, metavar="CONFIG", required=True)
    record.add_argument("--output", type=Path, metavar="DIRECTORY", required=True)
    action = record.add_mutually_exclusive_group(required=True)
    action.add_argument(
        "--receive", action="store_true", help="confirm permission to record with an explicit radio"
    )
    action.add_argument(
        "--simulate",
        action="store_true",
        help="use only configured synthetic sources, without waiting",
    )
    attach = commands.add_parser(
        "attach", help="write selected pass data into an existing SigMF recording"
    )
    attach.add_argument("metadata", type=Path)
    for command in (record, attach):
        command.add_argument("--plan", type=Path, required=True)
        command.add_argument("--select", type=int, action="append", required=True, metavar="INDEX")
    args = parser.parse_args(argv)
    try:
        if args.command == "cache":
            if args.tle and args.output.resolve() == args.tle.resolve():
                raise PassError("choose a separate output path for the orbit cache")
            elements = load_tle(args.tle) if args.tle else fetch_tle(args.fetch)
            _save(
                args.output,
                {"version": 1, "cached_at": utc_text(time.time()), "elements": elements},
            )
            print(f"cached {len(elements)} orbits")
        elif args.command == "plan":
            _plan(args)
        else:
            selected = _selected(args.plan, args.select)
            if args.command == "record":
                return _record(args, selected)
            _attach(args.metadata, selected)
    except PassError as error:
        print(error, file=sys.stderr)
        return 1
    except (
        OSError,
        ValueError,
        TypeError,
        KeyError,
        AttributeError,
        IndexError,
        OverflowError,
        sigmf.RecordingError,
    ):
        print(
            f"could not {args.command}; check inputs, dates and file permissions", file=sys.stderr
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
