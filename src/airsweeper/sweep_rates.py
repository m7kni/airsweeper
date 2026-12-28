"""Plan extra views only for sweep readers that cannot use the ordinary channel.

A rate is a minimum at the input of a reader, not the rate to which it
resamples internally. Never upsample the ordinary cut: its sidebands are gone.
Slice detectors tune from the recording themselves and do not use this bank.
"""

from collections.abc import Iterable

from airsweeper.channel import Channel, channel_rate
from airsweeper.detectors.base import Detector
from airsweeper.detectors.burst_formats import BurstFormats
from airsweeper.model import Candidate

# Whole-reader entry gates. A reader with several demodulators can still run
# the others when one mode is unavailable (see mode_floor below).
MINIMUM_HZ = {
    "ax25-1200": 5_801,
    "ax25-9600": 11_521,
    "broadcast-fm": 120_000,
    "dmr-short-lc": 12_500,
    "dsc-vhf": 5_801,
    "fast-pair": 200_000,
    "lj1200": 12_500,
    "qam-packet": 16_000,
    "radio-mic": 80_000,
    "tetra": 39_600,
}


def minimum_rate(reader: Detector) -> int:
    """A reader can publish its own entry gate for the sweep to honour."""
    return getattr(reader, "minimum_rate_hz", MINIMUM_HZ.get(reader.name, 0))


def mode_floor(reader: Detector, candidate: Candidate) -> int:
    """Minimum to try all applicable modes, including optional fallbacks."""
    name = reader.name
    width = candidate.width_hz
    if name == "burst-formats":
        return BurstFormats.length_rate(candidate) or (20_000 if width <= 50_000 else 16_000)
    if name == "srd":
        # CC and Pattern, then the alternate Z-Wave R2 clock fit. The
        # remaining high-rate modes start wider and need no faster channel.
        if 60_000 <= width <= 245_000:
            return 220_000
        if 245_000 < width <= 300_000:
            return 200_000
        if 40_000 <= width < 60_000:
            return 125_000
    if name == "packet-fec":
        return 19_200  # two samples per bit at 9600 baud
    if name == "telemetry":
        return 16_000
    if name == "pocsag":
        return 12_000
    return minimum_rate(reader)


def for_reader(reader: Detector, channel: Channel) -> Channel | None:
    """Keep the normal cut unless the reader requires the supplemental one."""
    needed = minimum_rate(reader)
    if reader.name == "srd" and channel.faster is not None:
        needed = mode_floor(reader, channel.candidate)
    if channel.rate_hz >= needed:
        return channel
    if channel.faster is not None and channel.faster.rate_hz >= needed:
        return channel.faster
    return None


def plan(
    candidates: Iterable[Candidate], detectors: Iterable[Detector], input_rate: int
) -> tuple[dict[int, tuple[int, int]], set[int]]:
    """Return extra (rate, width) requests and candidates with a rate refusal."""
    requests = {}
    refused = set()
    readers = [d for d in detectors if d.scope == "channel"]
    for candidate in candidates:
        base = channel_rate(candidate.width_hz, input_rate)
        floor = width = 0
        for reader in readers:
            needed = mode_floor(reader, candidate)
            if needed <= base or not reader.wants(candidate):
                continue
            if needed > input_rate:
                refused.add(candidate.id)
                continue
            floor = max(floor, needed)
            if reader.name == "burst-formats":
                # Keep both tones even when the survey saw only the middle.
                width = 50_000
        if floor:
            requests[candidate.id] = (floor, width)
    return requests, refused
