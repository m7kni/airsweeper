"""Which slices to record, and what a run will need."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace

from airsweeper.config import ConfigError, PassPlan, Radio
from airsweeper.sigmf import DTYPES
from airsweeper.slicing import DME_MARGIN_HZ, DME_MHZ, MODE_S, UAT, dme_channels
from airsweeper.sources.base import RadioInfo

OVERLAP_HZ = 100_000
MHZ = 1_000_000
LONGEST_S = 60.0
GAIN_TEST_S = 0.4
BYTES = {name: 2 * dtype.itemsize for name, dtype in DTYPES.items()}
COMPRESSED = {"ci16_le": 0.68, "cu8": 0.85, "ci8": 0.6}  # share that is left after zstd
SURVEY_BYTES_PER_S = 90_000
BACKLOG = 3  # raw recordings that may wait for each radio
OVERHEAD_S = 3.0  # tuning and gain tests, for each slice
# record and web, samples held for a slow disk, prepare, examine
MEMORY_MB = 600 + 512 + 1024 + 2048


@dataclass(frozen=True, slots=True)
class Slice:
    radio: str
    centre_hz: int
    rate_hz: int
    usable_hz: int
    gain: str | float = "auto"

    def capture_seconds(self, seconds: float) -> float:
        """The probe and the recording use the same space, one after the other."""
        return max(seconds, GAIN_TEST_S) if self.gain == "auto" else seconds


@dataclass(frozen=True, slots=True)
class Needs:
    slices: int
    recordings: int
    hours: float
    low_bytes: float  # if every slice can be kept in 8 bits
    high_bytes: float  # if none can
    waiting_bytes: float  # raw recordings before they are compressed
    memory_mb: int


def reach(radio: Radio, info: RadioInfo) -> tuple[int, int]:
    return max(radio.low_hz, info.low_hz), min(radio.high_hz or info.high_hz, info.high_hz)


def planned_rate(radio: Radio, info: RadioInfo) -> int:
    return radio.rate_hz or info.rates[0]


def _shift_for_dme(centre: int, place: int, half: int, low: int, high: int) -> int:
    """Use the slack at the end, then pull back only far enough to cover a split channel."""
    room = half - DME_MARGIN_HZ
    if room < 0:
        return centre
    # The last slice can move up so long as its lower edge still reaches place.
    last = (high - 1) // MHZ
    if centre + half >= high and last in DME_MHZ and last * MHZ >= low:
        centre = max(centre, min(place + half, last * MHZ - room))
    # The preceding slice ends at place + OVERLAP_HZ. Skip an exact fit there
    # so even a 400 kHz slice advances when the channel fills it completely.
    first = (place + OVERLAP_HZ - DME_MARGIN_HZ) // MHZ + 1
    if first in DME_MHZ and low <= first * MHZ < high:
        centre = min(centre, first * MHZ + room)
    return centre


def _packed_centres(gaps: Mapping[int, int], usable: int) -> list[int]:
    """One tuning per maximal group of channels that fit together, lowest first."""
    # Each channel permits an interval of tunings. Once the next interval
    # misses their intersection, no single recording can include it as well.
    groups: list[tuple[int, int]] = []
    for hz, margin in sorted(gaps.items()):
        room = usable // 2 - margin
        if groups and hz - room <= groups[-1][1]:
            left, right = groups[-1]
            groups[-1] = max(left, hz - room), min(right, hz + room)
        else:
            groups.append((hz - room, hz + room))
    return [(left + right) // 2 for left, right in groups]


def _requested_dme(ranges: Sequence[tuple[int, int]], low: int, high: int) -> set[int]:
    return {
        mhz
        for mhz in DME_MHZ
        if low <= mhz * MHZ < high and any(a <= mhz * MHZ < b for a, b in ranges)
    }


def slices(
    plan: PassPlan,
    radios: Sequence[tuple[Radio, RadioInfo]],
    *,
    warn: Callable[[str], None] | None = None,
) -> list[Slice]:
    """Cover the ranges of a pass from the bottom up, dealing slices in turn to the radios that reach them."""
    # HF+ has two disjoint bands. Split coverage, not the receiver's identity.
    radios = [
        (radio, band)
        for radio, info in radios
        for band in (
            (replace(info, high_hz=31_000_000), replace(info, low_hz=60_000_000))
            if radio.driver == "airspyhf"
            else (info,)
        )
        if reach(radio, band)[0] < reach(radio, band)[1]
    ]
    if not radios:
        return []
    ranges: list[tuple[int, int]] = []
    for low, high in sorted((round(a * MHZ), round(b * MHZ)) for a, b in plan.ranges_mhz):
        if ranges and low < ranges[-1][1]:
            ranges[-1] = (ranges[-1][0], max(ranges[-1][1], high))
        else:
            ranges.append((low, high))
    if not ranges:
        ends = [reach(radio, info) for radio, info in radios]
        ranges = [(min(low for low, _ in ends), max(high for _, high in ends))]
    out: list[Slice] = []
    turn = 0
    for low, high in ranges:
        place = low
        while place < high:
            able = [
                (radio, info)
                for radio, info in radios
                if reach(radio, info)[0] <= place < reach(radio, info)[1]
            ]
            if not able:
                starts = [reach(r, i)[0] for r, i in radios if reach(r, i)[0] > place]
                if not starts:
                    break
                place = min(starts)
                continue
            radio, info = able[turn % len(able)]
            turn += 1
            rate = planned_rate(radio, info)
            usable = round(info.usable_hz(rate))
            bottom, limit = reach(radio, info)
            if radio.driver == "ka9q":
                out.append(Slice(radio.label, radio.ka9q_centre_hz, rate, usable, 0.0))
                place = limit
                continue
            if usable <= 2 * OVERLAP_HZ:  # the next slice would not start above this one
                missed = len(_requested_dme(ranges, bottom, limit))
                noun = "channel" if missed == 1 else "channels"
                detail = f". It misses {missed} DME {noun}" if missed else ""
                raise ConfigError(
                    f"{radio.label}: rate_hz {rate} is too low. A slice would be "
                    f"{usable / 1e3:g} kHz wide and must be over {2 * OVERLAP_HZ / 1e3:g} kHz{detail}"
                )
            # the last one sits in the middle of what is left, and none is tuned past the end of its radio
            centre = min(place + usable // 2, (place + high) // 2, limit)
            if plan.aviation:
                centre = _shift_for_dme(
                    centre, place, usable // 2, max(low, bottom), min(high, limit)
                )
            gain = plan.gain if plan.gain != "" else radio.gain
            out.append(Slice(radio.label, centre, rate, usable, gain))
            top = centre + usable // 2
            if top >= high:
                break
            place = top - OVERLAP_HZ
    # A tuning has only one resume key per radio, visit and recording part.
    out = list(dict.fromkeys(out))
    _fill_aviation_gaps(out, plan, ranges, radios, warn)
    return out


def _fill_aviation_gaps(
    out: list[Slice],
    plan: PassPlan,
    ranges: Sequence[tuple[int, int]],
    radios: Sequence[tuple[Radio, RadioInfo]],
    warn: Callable[[str], None] | None,
) -> None:
    # The whole channel must fit in one recording, but that recording can come from any radio.
    fixed = {
        ch.hz: ch
        for ch in (UAT, MODE_S)
        if any(a <= ch.hz < b for a, b in ranges)
        and not any(ch.fits(s.centre_hz, s.usable_hz, s.rate_hz) for s in out)
    }
    tunings = []
    dme: set[int] = set()
    for radio, info in radios:
        low, high = reach(radio, info)
        rate = planned_rate(radio, info)
        usable = round(info.usable_hz(rate))
        if radio.driver != "ka9q":
            tunings.append((radio, low, high, rate, usable))
        if plan.aviation or warn:
            dme.update(_requested_dme(ranges, low, high))
    for item in out:
        if not dme:
            break
        dme.difference_update(dme_channels(item.centre_hz, item.usable_hz))

    def dme_gaps(low: int, high: int) -> dict[int, int]:
        return {mhz * MHZ: DME_MARGIN_HZ for mhz in dme if low <= mhz * MHZ < high}

    def add(radio: Radio, centre: int, rate: int, usable: int) -> None:
        gain = plan.gain if plan.gain != "" else radio.gain
        out.append(Slice(radio.label, centre, rate, usable, gain))
        dme.difference_update(dme_channels(centre, usable))

    # A recording for UAT or Mode S can fill nearby DME gaps too. Add these first,
    # then plan DME-only recordings for channels still missing across all radios.
    for radio, low, high, rate, usable in tunings:
        gaps = {
            hz: ch.margin_hz
            for hz, ch in fixed.items()
            if low <= hz < high and ch.fits(hz, usable, rate)
        }
        if not gaps:
            continue
        if plan.aviation:
            # At a shared centre the larger UAT or Mode S margin takes precedence.
            centres = _packed_centres(dme_gaps(low, high) | gaps, usable)
        else:
            centres = list(gaps)
        for centre in centres:
            covered = [hz for hz, ch in fixed.items() if ch.fits(centre, usable, rate)]
            if covered:
                add(radio, centre, rate, usable)
                for hz in covered:
                    del fixed[hz]

    if plan.aviation:
        for radio, low, high, rate, usable in tunings:
            if usable >= 2 * DME_MARGIN_HZ:
                for centre in _packed_centres(dme_gaps(low, high), usable):
                    add(radio, centre, rate, usable)

    if not warn:
        return
    for radio, low, high, rate, usable in tunings:
        for hz, ch in fixed.items():
            if low <= hz < high:
                reason = f"needs {2 * ch.margin_hz / MHZ:g} MHz of usable width"
                if rate <= 2 * ch.filter_hz:
                    reason = f"needs a rate above {2 * ch.filter_hz / MHZ:g} MS/s"
                warn(f"warning: {plan.name}, {radio.label}: {ch.name} at {hz / MHZ:g} MHz {reason}")
        missing = {mhz for mhz in dme if low <= mhz * MHZ < high}
        if missing:
            noun = "channel" if len(missing) == 1 else "channels"
            reason = (
                "The radio needs at least 400 kHz of usable width"
                if usable < 2 * DME_MARGIN_HZ
                else "Each needs 200 kHz on both sides in one slice"
            )
            warn(
                f"warning: {plan.name}, {radio.label} misses {len(missing)} DME {noun}, "
                f"including {min(missing)} MHz. {reason}"
            )


def parts(seconds: float) -> list[float]:
    """A long stay on one slice becomes several recordings."""
    whole = int(seconds // LONGEST_S)
    rest = seconds - whole * LONGEST_S
    return [LONGEST_S] * whole + ([rest] if rest > 0 else [])


def needs(
    passes: Sequence[PassPlan], radios: Sequence[tuple[Radio, RadioInfo]], lossless: bool = False
) -> Needs:
    formats: Mapping[str, str] = {radio.label: info.format for radio, info in radios}
    count = recordings = 0
    low = high = 0.0
    time_of: dict[str, float] = dict.fromkeys(formats, 0.0)
    biggest: dict[str, float] = dict.fromkeys(formats, 0.0)
    writing: dict[str, float] = dict.fromkeys(formats, 0.0)
    for plan in passes:
        for item in slices(plan, radios):
            format_ = formats[item.radio]
            samples = item.rate_hz * plan.seconds * plan.visits
            raw = samples * BYTES[format_]
            extra = SURVEY_BYTES_PER_S * item.rate_hz / 1e7 * plan.seconds * plan.visits
            # Budget the raw size for formats without a measured saving, including bladeRF floats.
            stored = raw * COMPRESSED.get(format_, 1.0)
            high += stored + extra
            small = format_ == "ci16_le" and not lossless
            low += (samples * BYTES["ci8"] * COMPRESSED["ci8"] if small else stored) + extra
            count += 1
            recordings += plan.visits * len(parts(plan.seconds))
            time_of[item.radio] += plan.visits * (plan.seconds + OVERHEAD_S)
            longest = min(plan.seconds, LONGEST_S)
            per_second = item.rate_hz * BYTES[format_]
            biggest[item.radio] = max(biggest[item.radio], longest * per_second)
            writing[item.radio] = max(
                writing[item.radio], item.capture_seconds(longest) * per_second
            )
    waiting = sum(biggest.values()) * BACKLOG + sum(writing.values())
    hours = max(time_of.values(), default=0.0) / 3600
    return Needs(count, recordings, hours, low, high, waiting, MEMORY_MB)
