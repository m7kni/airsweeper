"""DMR Short Link Control from the common announcement channel (CACH).

ETSI TS 102 361-1 V2.6.1 clauses 7.1.4, 9.1.7, B.2.3 and B.3.7.
The four CACH fragments are independent of sync in the intervening traffic.
Keep only the fact that the Short LC passed, never its contents.

For independent random dibits, each 7-bit TACT has two free bits once the
fragment order is fixed. Alternating slots remove three more, giving 23 checks.
The 68-bit product code adds 32 and the CRC another eight. Even counting both
polarities at all 240,000 sample starts in five seconds gives less than 6e-14
by the union bound. No correction or stitching across gaps.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from typing import Literal

import numpy as np
from numpy.typing import NDArray

from airsweeper import listen_dmr
from airsweeper.channel import Channel
from airsweeper.detectors.base import Context
from airsweeper.detectors.fourfsk import Bank, wants_narrow
from airsweeper.model import Candidate, Certainty, Evidence, Fact

SLOT = 144  # symbols
CACH = 12
SYNC_OFFSET = 66  # the packet reader numbers symbols relative to burst sync
CHECK = "Four TACT, BPTC(68,36) and CRC-8"


def _checked(fm: NDArray[np.floating]) -> bool:
    """Try sample phases with the right TACT pattern, on either polarity."""
    step = listen_dmr.SPS
    stride = SLOT * step
    count = fm.size - 3 * stride - (CACH - 1) * step
    if count <= 0:
        return False
    # TACT occupies only the sign bits of these seven dibits. The parity
    # equations each involve four signs, so they survive a polarity reversal.
    sign = fm < 0
    a, slot, high, low, p, q, r = (
        sign[i * step : i * step + count + 3 * stride] for i in (0, 2, 4, 6, 7, 9, 11)
    )
    valid = ~((a ^ slot ^ high ^ p) | (slot ^ high ^ low ^ q) | (a ^ slot ^ low ^ r))
    # Link control starts 01, continues 11 twice and ends 10. The first
    # high bit tells us which way up the signal is.
    starts = valid[:count] & (high[:count] != low[:count])
    for k in range(1, 4):
        at = slice(k * stride, k * stride + count)
        starts &= (
            valid[at]
            & (slot[at] == (slot[:count] ^ bool(k % 2)))
            & (high[at] != high[:count])
            & (low[at] == (low[:count] ^ (k == 3)))
        )

    for start in np.flatnonzero(starts)[:128]:

        def dibits(offset: int, length: int, start: int = int(start)) -> NDArray[np.uint8]:
            first = start + (offset + SYNC_OFFSET) * step
            hz = fm[first : first + length * step : step]
            return ((hz < 0) ^ high[start]).astype(np.uint8) * 2 + (abs(hz) > 1296)

        first_slot = int(slot[start] ^ high[start])
        if listen_dmr._short_word(dibits, first_slot) is not None:
            return True
    return False


class ShortLink:
    name = "dmr-short-lc"
    version = 4
    scope: Literal["channel"] = "channel"
    types = ("dmr-short-lc",)
    needs: tuple[str, ...] = ()
    facts: Mapping[str, Fact] = {
        "symbol_rate": Fact("Bd", 4800, 4800),
        "check": Fact(words=frozenset({CHECK})),
    }

    def wants(self, candidate: Candidate) -> bool:
        # At high sample rates the survey resolves the guard dips and splits one
        # transmission into spans under 0.1 s. Count the total time on air. The
        # channel joins the padded spans, and examine needs 0.1 s without a gap.
        return wants_narrow(candidate)

    def examine(self, subject: Channel, context: Context) -> Iterator[Evidence]:
        if not self.wants(subject.candidate) or subject.rate_hz < 12_500:
            return
        bank = Bank.for_channel(subject)
        if abs(bank.centre) > 3125 or len(bank.iq) < 0.1 * bank.rate:
            return
        fm = listen_dmr._discriminator(bank.iq, bank.rate)
        # Repeated control blocks can pull the mean towards one symbol.
        # Exact base syncs give the carrier independently of the payload.
        offsets = [
            offset
            for _, name, errors, offset, _ in listen_dmr._hits(fm)
            if name.startswith("base") and not errors and abs(offset) <= 3125
        ]
        centre = float(np.median(offsets)) if len(offsets) >= 2 else bank.centre
        if _checked(fm - centre):
            facts = {"symbol_rate": 4800, "check": CHECK}
            yield Evidence(self.types[0], Certainty.DECODED, facts=facts)


DETECTORS = (ShortLink(),)
