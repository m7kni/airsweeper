"""MDC1200 and FleetSync, as described in airsweeper.calling. Expose counts only.

Over 20 seconds there are at most 240,000 candidate starts on the 12 kHz
clock. FleetSync requires 32 fixed symbols and 16 check bits. MDC requires
39 fixed transitions and a 16-bit CRC even before checking the parity stream.
The union bound for independent noise is below one in a billion recordings.
"""

from collections import Counter
from collections.abc import Iterator, Mapping
from typing import Literal

from airsweeper.calling import bursts
from airsweeper.channel import Channel
from airsweeper.detectors.base import Context
from airsweeper.detectors.fourfsk import wants_narrow
from airsweeper.model import Candidate, Certainty, Evidence, Fact, score_count


class Calling:
    name = "calling"
    version = 2
    scope: Literal["channel"] = "channel"
    minimum_rate_hz = 12_500
    types = ("mdc1200", "fleetsync")
    needs: tuple[str, ...] = ()
    facts: Mapping[str, Fact] = {"frames": Fact("", 1, 10000)}

    def wants(self, candidate: Candidate) -> bool:
        return wants_narrow(candidate)

    def examine(self, subject: Channel, context: Context) -> Iterator[Evidence]:
        if subject.rate_hz < self.minimum_rate_hz:
            return
        counts = Counter(
            mode
            for piece in subject.pieces
            for _, _, mode, _, _ in bursts(subject.iq[piece], subject.rate_hz)
        )
        for mode, count in counts.items():
            yield Evidence(mode, Certainty.DECODED, score_count(count, 1), {"frames": count})


DETECTORS = (Calling(),)
