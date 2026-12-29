"""Name the QAM packet bursts that airsweeper.listen_qam_packet finds and checks.

That module describes the measured format. A QPSK frame that passes its BCH(127,71)
code is decoded. Above four repairs per word it must also pass CRC-16/X-25.
Other bursts are measured at best. The harvest does not
compare that module for this detector, so raise the version here when its results change.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping

from airsweeper.channel import Channel
from airsweeper.listen_qam_packet import CHECK, SHORTEST, bursts
from airsweeper.model import Candidate, Certainty, Evidence, Fact, score_count

from .base import Context

NEEDED = 3  # bursts before the training alone names anything
TRACKED = 400  # frames to follow in one cut


class QamPacket:
    name = "qam-packet"
    version = 2
    scope = "channel"
    needs: tuple[str, ...] = ()
    types = ("qam-packet-10k",)
    facts: Mapping[str, Fact] = {
        "bursts": Fact("", 1, 100_000),
        "frames": Fact("", 1, TRACKED),
        "bytes": Fact("", 1, 511),
        "check": Fact(words=frozenset({CHECK})),
    }

    def wants(self, candidate: Candidate) -> bool:
        return 4000 <= candidate.width_hz <= 25_000 and candidate.longest_s >= SHORTEST

    def examine(self, subject: Channel, context: Context) -> Iterator[Evidence]:
        count, sizes = 0, []
        for piece in subject.pieces:
            for burst in bursts(subject.iq[piece], subject.rate_hz, TRACKED - len(sizes)):
                count += 1
                if burst.data:
                    sizes.append(burst.data)
        if sizes:
            yield Evidence(
                "qam-packet-10k",
                Certainty.DECODED,
                score_count(len(sizes), 1),
                {
                    "bursts": count,
                    "frames": len(sizes),
                    "bytes": max(sizes),
                    "check": CHECK,
                },
            )
        elif count >= NEEDED:
            yield Evidence(
                "qam-packet-10k",
                Certainty.MEASURED,
                score_count(count, NEEDED),
                {"bursts": count},
            )


DETECTORS = (QamPacket(),)
