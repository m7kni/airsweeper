"""Which slices to record, and what a run will need."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass

from airsweeper.config import ConfigError, PassPlan, Radio
from airsweeper.sigmf import DTYPES
from airsweeper.slicing import DME_MHZ, MODE_S, UAT, dme_channels
from airsweeper.sources.base import RadioInfo

OVERLAP_HZ = 100_000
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


def slices(
    plan: PassPlan,
    radios: Sequence[tuple[Radio, RadioInfo]],
    *,
    warn: Callable[[str], None] | None = None,
) -> list[Slice]:
    """Cover the ranges of a pass from the bottom up, dealing slices in turn to the radios that reach them."""
    if not radios:
        return []
    ranges = [(round(a * 1e6), round(b * 1e6)) for a, b in plan.ranges_mhz]
    if not ranges:
        ends = [reach(radio, info) for radio, info in radios]
        ranges = [(min(low for low, _ in ends), max(high for _, high in ends))]
    out: list[Slice] = []
    turn = 0
    for low, high in sorted(ranges):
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
            usable = round(rate * info.usable)
            if usable <= 2 * OVERLAP_HZ:  # the next slice would not start above this one
                raise ConfigError(
                    f"{radio.label}: rate_hz {rate} is too low; a slice would be {usable / 1e3:.0f} kHz wide and must be over {2 * OVERLAP_HZ / 1e3:.0f} kHz"
                )
            # the last one sits in the middle of what is left, and none is tuned past the end of its radio
            centre = min(place + usable // 2, (place + high) // 2, reach(radio, info)[1])
            gain = plan.gain if plan.gain != "" else radio.gain
            out.append(Slice(radio.label, centre, rate, usable, gain))
            top = centre + usable // 2
            if top >= high:
                break
            place = top - OVERLAP_HZ
    # Preserve the ordinary tiling and its round-robin order. A detector reading one
    # recording cannot join the two halves of a transmission across a slice boundary.
    for radio, info in radios:
        low, high = reach(radio, info)
        requested = [(max(low, a), min(high, b)) for a, b in ranges]
        rate = planned_rate(radio, info)
        usable = round(rate * info.usable)
        mine = [s for s in out if s.radio == radio.label]
        for channel in (UAT, MODE_S):
            hz = channel.hz
            if not any(a <= hz < b for a, b in requested):
                continue
            if not channel.fits(hz, usable, rate):
                if warn:
                    reason = f"needs {2 * channel.margin_hz / 1e6:g} MHz of usable width"
                    if rate <= 2 * channel.filter_hz:
                        reason = f"needs a rate above {2 * channel.filter_hz / 1e6:g} MS/s"
                    warn(
                        f"warning: {plan.name}, {radio.label}: {channel.name} at {hz / 1e6:g} MHz {reason}"
                    )
            elif not any(channel.fits(s.centre_hz, usable, rate) for s in mine):
                gain = plan.gain if plan.gain != "" else radio.gain
                extra = Slice(radio.label, hz, rate, usable, gain)
                mine.append(extra)
                out.append(extra)
        if warn:
            missing = {
                mhz for mhz in DME_MHZ if any(a <= mhz * 1_000_000 < b for a, b in requested)
            }
            for item in mine:
                missing.difference_update(dme_channels(item.centre_hz, usable))
            if missing:
                warn(
                    f"warning: {plan.name}, {radio.label}: {len(missing)} DME channel(s) lack "
                    f"200 kHz on each side in one slice, including {min(missing)} MHz"
                )
    return out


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
