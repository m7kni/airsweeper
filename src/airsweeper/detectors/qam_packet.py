"""Name the QAM packet bursts that airsweeper.listen_qam_packet finds and checks.

That module describes the measured format. A QPSK frame that passes its BCH(127,71)
code is decoded. Above four repairs per word it must also pass CRC-16/X-25.
Uncoded 16QAM and 64QAM frames are decoded when CRC-16/X-25 passes. Other
bursts are measured at best. The harvest does not
compare that module for this detector, so raise the version here when its results change.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping

from airsweeper.channel import Channel
from airsweeper.listen_qam_packet import CHECK, CRC_CHECK, SHORTEST, bursts
from airsweeper.model import Candidate, Certainty, Evidence, Fact, score_count

from .base import Context

NEEDED = 3  # bursts before the training alone names anything
TRACKED = 400  # frames to follow in one cut


class QamPacket:
    name = "qam-packet"
    version = 3
    scope = "channel"
    needs: tuple[str, ...] = ()
    types = ("qam-packet-10k",)
    facts: Mapping[str, Fact] = {
        "bursts": Fact("", 1, 100_000),
        "frames": Fact("", 1, TRACKED),
        "bytes": Fact("", 1, 511),
        "check": Fact(words=frozenset({CHECK, CRC_CHECK})),
    }

    def wants(self, candidate: Candidate) -> bool:
        return 4000 <= candidate.width_hz <= 25_000 and candidate.longest_s >= SHORTEST

    def examine(self, subject: Channel, context: Context) -> Iterator[Evidence]:
        count, sizes, checks = 0, [], set()
        for piece in subject.pieces:
            for burst in bursts(subject.iq[piece], subject.rate_hz, TRACKED - len(sizes)):
                count += 1
                if burst.data:
                    sizes.append(burst.data)
                    if burst.check:
                        checks.add(burst.check)
        if sizes:
            yield Evidence(
                "qam-packet-10k",
                Certainty.DECODED,
                score_count(len(sizes), 1),
                {
                    "bursts": count,
                    "frames": len(sizes),
                    "bytes": max(sizes),
                    "check": CHECK if CHECK in checks else CRC_CHECK,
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
