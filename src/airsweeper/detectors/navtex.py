"""NAVTEX bulletins (ITU-R M.540, SITOR-B in ITU-R M.476, CCIR 476 alphabet).

At 100 baud a character takes 70 ms. Its second copy starts 350 ms later,
after four intervening characters. Either copy can repair a weight error,
but two different legal words are ambiguous. Keep no text or identifiers.

Even ignoring framing, require eight exact legal pairs in the first sixteen
characters. For independent random bits the chance per alignment is at most
C(16,8) * (35/128**2)**8 < 6e-18. A 20 second channel at four timings and
both polarities gives at most 16,000 starts.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from typing import Literal

import numpy as np

from airsweeper.channel import Channel
from airsweeper.detectors.base import Context
from airsweeper.detectors.dsc import DscMf
from airsweeper.detectors.hdlc import Bits, slices, to_rate
from airsweeper.model import CARRIES, Candidate, Certainty, Evidence, Fact, score_count

# CCIR 476 words, first transmitted bit in the low position. Recognise the
# envelope in code space rather than translating the body into message text.
LETTERS = bytes.fromhex(
    "47 72 1d 53 56 1b 35 69 4d 17 1e 65 39 59 71 2d 2e 55 4b 74 4e 3c 27 3a 2b 63"
)
DIGITS = bytes(LETTERS[ord(key) - ord("A")] for key in "QWERTYUIOP")
LETTER = b"[" + re.escape(LETTERS) + b"]"
DIGIT = b"[" + re.escape(DIGITS) + b"]"
# ZCZC, space, two letters, figures shift, two digits, optional letters shift.
HEADER = re.compile(
    re.escape(bytes.fromhex("63 1d 63 1d 5c"))
    + LETTER * 2
    + b"\x36"
    + DIGIT * 2
    + b"\x5a?\x78+\x6c"
)
# No erasures or phasing signals in the body. A letters shift can precede NNNN.
BODY = re.compile(rb"[^\x00\x0f\x33\x66]+?\x78\x6c\x5a?\x59{4}")
VALID = np.array([word.bit_count() == 4 for word in range(128)])


def bulletin(bits: Bits) -> bool:
    """Check both copies and the NAVTEX envelope at every bit alignment."""
    if bits.size < 16 * 14 + 28:
        return False
    words = np.zeros(bits.size - 6, dtype=np.uint8)
    for shift in range(7):
        words |= bits[shift : shift + words.size] << shift
    first, repeat = words[:-35], words[35:]
    agree = VALID[first] & (first == repeat)
    repaired = np.where(VALID[first], first, repeat)
    repaired[~VALID[repaired] | (VALID[first] & VALID[repeat] & ~agree)] = 0
    for phase in range(14):
        stream = repaired[phase::14].tobytes()
        for header in HEADER.finditer(stream):
            start = header.start()
            if np.count_nonzero(agree[phase::14][start : start + 16]) < 8:
                continue
            if BODY.match(stream, header.end()):
                return True
    return False


class Navtex:
    name = "navtex"
    version = 1
    scope: Literal["channel"] = "channel"
    types = ("navtex",)
    needs = ()
    facts: Mapping[str, Fact] = {"carries": CARRIES}

    def wants(self, candidate: Candidate) -> bool:
        return DscMf().wants(candidate)

    def examine(self, subject: Channel, context: Context) -> Iterable[Evidence]:
        if subject.seconds < 3.0 or subject.rate_hz < 3200:
            return
        middle, share = DscMf.middle(subject)
        if share < 0.2:
            return
        n = np.arange(subject.iq.size)
        turn = np.exp(-2j * np.pi * middle / subject.rate_hz * n).astype(np.complex64)
        iq = to_rate(subject.iq * turn, subject.rate_hz, 1000)
        tone = np.exp(2j * np.pi * 85 / 1000 * np.arange(10))
        low = np.abs(np.convolve(iq, tone.conj(), mode="same"))
        high = np.abs(np.convolve(iq, tone, mode="same"))
        for bits in slices(low - high, [], 10.0):
            if bulletin(bits) or bulletin(1 - bits):
                yield Evidence(self.name, Certainty.DECODED, score_count(1, 1), {"carries": "data"})
                return


DETECTORS = (Navtex(),)
