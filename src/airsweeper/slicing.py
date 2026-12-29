"""Fixed aviation channel requirements shared by the planner and detectors."""

import math
from dataclasses import dataclass


@dataclass(frozen=True)
class FixedChannel:
    """Room a detector needs in a single recording, measured on the raw IQ passband."""

    name: str
    hz: int
    margin_hz: int
    filter_hz: int = 0

    def fits(self, centre_hz: int, usable_hz: int, rate_hz: int) -> bool:
        # The last FFT bin centre falls short of the edge even when the channel fits exactly.
        return (
            abs(centre_hz - self.hz) + self.margin_hz <= usable_hz // 2
            and rate_hz > 2 * self.filter_hz
        )


MODE_S = FixedChannel("Mode S", 1_090_000_000, 700_000)
UAT = FixedChannel("UAT", 978_000_000, 600_000, filter_hz=700_000)
DME_MHZ = range(960, 1216)
DME_MARGIN_HZ = 200_000


def dme_channels(centre_hz: int, usable_hz: int) -> range:
    """DME centres in whole MHz with 200 kHz of usable spectrum on either side."""
    room = usable_hz // 2 - DME_MARGIN_HZ
    first = max(DME_MHZ.start, math.ceil((centre_hz - room) / 1e6))
    stop = min(DME_MHZ.stop, (centre_hz + room) // 1_000_000 + 1)
    return range(first, stop)
