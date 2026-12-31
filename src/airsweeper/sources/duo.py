"""Paired RSPduo file captures, using one service lock and one driver child."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory

from airsweeper import duo_control
from airsweeper.config import ConfigError, PassPlan, Radio, load
from airsweeper.plan import parts, planned_rate, reach, slices
from airsweeper.sigmf import Meta, recording_name, write_meta
from airsweeper.sources import Capture, RadioInfo, open_source


def _pairs(
    plan: PassPlan, radio: Radio, info: RadioInfo, fixed: int | None
) -> Iterator[tuple[int, int]]:
    centres = iter(item.centre_hz for item in slices(plan, [(radio, info)], warn=print))
    for centre in centres:
        # An odd last slice records the same frequency on both tuners.
        yield centre, fixed if fixed is not None else next(centres, centre)


def _save(
    radio: Radio,
    info: RadioInfo,
    centre: int,
    capture: Capture,
    path: Path,
    plan: PassPlan,
    visit: int,
    part: int,
) -> None:
    name = recording_name(capture.start, centre, radio.label)
    rate = planned_rate(radio, info)
    data = path.with_name(name + ".sigmf-data")
    path.rename(data)
    write_meta(
        path.parent,
        Meta(
            name=name,
            format=info.format,
            full_scale=info.full_scale,
            rate_hz=rate,
            centre_hz=centre,
            samples=capture.samples,
            start=capture.start.isoformat().replace("+00:00", "Z"),
            file=data.name,
            radio=radio.label,
            usable_hz=round(info.usable_hz(rate)),
            gain=capture.gain,
            dropped=capture.dropped,
            gaps=capture.gaps,
            rf_chain=capture.rf_chain,
            global_index=capture.global_index,
            driver=radio.driver,
            pass_name=plan.name,
            visit=visit,
            part=part,
            antenna_type=radio.antenna_type,
            acq_scale_factor=radio.acq_scale_factor,
            attenuation_db=radio.attenuation_db,
        ),
    )


def record_duo(
    radios: tuple[Radio, ...],
    plans: list[PassPlan],
    output: Path,
    fixed: int | None,
    *,
    visit_offset: int = 0,
) -> int:
    """Publish each finished pair as an importable SigMF directory, never a partial pair."""
    if len(radios) != 2 or {radio.channel for radio in radios} != {0, 1}:
        raise ConfigError("record-duo needs two radio entries, channels 0 and 1")
    first, second = sorted(radios, key=lambda radio: radio.channel)
    for radio in radios:
        if (
            radio.driver != "sdrplay"
            or radio.soapy_driver != "sdrplay"
            or radio.device_args != {"mode": "DT"}
        ):
            raise ConfigError("record-duo needs local SDRplay and device_args = {mode = 'DT'}")
        if not radio.gains:
            raise ConfigError("set rfgr and ifgr for each tuner")
        if radio.clock_source or radio.time_source or radio.direct_sampling is not None:
            raise ConfigError("record-duo does not support separate clocks or direct sampling")
    if (
        first.serial != second.serial
        or first.rate_hz != second.rate_hz
        or first.bandwidth_hz != second.bandwidth_hz
    ):
        raise ConfigError("both tuners must share the serial, rate and filter width")
    if fixed is None and (first.low_hz, first.high_hz) != (second.low_hz, second.high_hz):
        raise ConfigError("both tuners must cover the shared sweep")
    count = 0
    with closing(open_source(first)) as source:
        info = source.describe()
        rate = planned_rate(first, info)
        low, high = reach(second, info)
        if fixed is not None and not low <= fixed <= high:
            raise ConfigError("fixed frequency outside tuner 2 range")
        output.mkdir(parents=True, exist_ok=True)
        for plan in plans:
            for visit in range(plan.visits):
                for centres in _pairs(plan, first, info, fixed):
                    for part, seconds in enumerate(parts(plan.seconds)):
                        with TemporaryDirectory(dir=output, prefix=".pending-") as tmp:
                            folder = Path(tmp)
                            paths = (folder / "a.part", folder / "b.part")
                            pair = source.capture_pair(second, centres, rate, seconds, paths)
                            for radio, centre, capture, path in zip(
                                (first, second), centres, pair, paths, strict=True
                            ):
                                _save(
                                    radio,
                                    info,
                                    centre,
                                    capture,
                                    path,
                                    plan,
                                    visit + visit_offset,
                                    part,
                                )
                            folder.rename(
                                output / ("pair-" + folder.name.removeprefix(".pending-"))
                            )
                            count += 1
    return count


def _single(radio: Radio, plan: PassPlan, output: Path, visit: int) -> int:
    count = 0
    with closing(open_source(radio)) as source:
        info = source.describe()
        output.mkdir(parents=True, exist_ok=True)
        for item in slices(plan, [(radio, info)], warn=print):
            for part, seconds in enumerate(parts(plan.seconds)):
                with TemporaryDirectory(dir=output, prefix=".pending-") as tmp:
                    folder = Path(tmp)
                    path = folder / "a.part"
                    # Explicit gain stages replace the overall gain on every profile.
                    capture = source.capture(item.centre_hz, item.rate_hz, seconds, 0, path)
                    _save(radio, info, item.centre_hz, capture, path, plan, visit, part)
                    folder.rename(output / ("single-" + folder.name.removeprefix(".pending-")))
                    count += 1
    return count


def controlled(
    radios: tuple[Radio, ...],
    plans: list[PassPlan],
    output: Path,
    fixed: int | None,
    folder: Path,
    single_config: Path,
) -> int:
    """Only local settings supply antennas, rates, gain reductions and authorised ranges."""
    singles = {r.label: r for r in load(single_config).radios}
    if len(radios) != 2 or set(singles) != {r.label for r in radios}:
        raise ConfigError("match both single tuner labels to the paired settings")
    first, second = sorted(radios, key=lambda r: r.channel)
    if (first.low_hz, first.high_hz) != (second.low_hz, second.high_hz):
        raise ConfigError("viewer control needs both tuners to cover the shared sweep")
    for radio in radios:
        solo = singles[radio.label]
        if (
            solo.driver != "sdrplay"
            or solo.soapy_driver != "sdrplay"
            or solo.device_args != {"mode": "ST"}
            or solo.channel != 0
            or not solo.gains
            or not solo.antenna
            or solo.serial != radio.serial
            or (solo.low_hz, solo.high_hz) != (radio.low_hz, radio.high_hz)
        ):
            raise ConfigError(
                "use local ST channel 0, named antenna, both gain reductions, same device and range"
            )
    if singles[first.label].antenna == singles[second.label].antenna:
        raise ConfigError("choose a different antenna input for each single tuner")
    total = sum(plan.visits for plan in plans)
    remaining = total
    count = 0
    with duo_control.session(folder, fixed=fixed is not None, last=total == 1) as mode:
        for plan in plans:
            for visit in range(plan.visits):
                if remaining != total:
                    mode = duo_control.start_visit(folder, last=remaining == 1)
                remaining -= 1
                if mode in ("first", "second"):
                    solo = singles[first.label if mode == "first" else second.label]
                    count += _single(solo, plan, output, visit)
                else:
                    count += record_duo(
                        radios,
                        [replace(plan, visits=1)],
                        output,
                        fixed if mode == "fixed" else None,
                        visit_offset=visit,
                    )
    return count
