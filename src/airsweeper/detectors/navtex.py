"""NAVTEX bulletins (ITU-R M.540, SITOR-B in ITU-R M.476, CCIR 476 alphabet).

At 100 baud a character takes 70 ms. Its second copy starts 350 ms later,
after four intervening characters. Either copy can repair a weight error,
but two different legal traffic words are ambiguous. Keep no text or identifiers.

ITU-R M.625-4 sections 4.4.2 and 4.6.2 place phasing signal 2 in DX
and signal 1 in RX during collective traffic breaks. Four consecutive
pairs are recommended per 100 DX positions. Scale the five groups allowed
in a minute to the ten-minute reader limit. This is a search limit, not a
limit imposed by the standard. Phasing never contributes a matching pair
or changes the alignment or header tests.

Even ignoring framing, require eight exact legal pairs in the first sixteen
characters. The pairs use disjoint bits: first copies start every 14 bits,
repeats 35 bits later, in the intervening slots. For independent fair bits
the chance per start is at most C(16,8) * (35/128**2)**8 < 6e-18.

The 14 phases partition all possible start bits. With one selected tone pair,
20 seconds at 100 baud, four timings and both polarities give at most 16,000
starts per channel. The union bound for 6,000 survey candidates is below
6e-10 per recording, still below 1e-6 even with a million extra channels
from slice detectors. The long pass adds at most 4 * 600 * 100 * 4 * 2 starts,
less than 2e-11 extra risk. Starts need not be independent.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import replace
from typing import Literal

import numpy as np

from airsweeper.channel import KEEP_S, Channel
from airsweeper.detectors.base import Context, SliceSubject
from airsweeper.detectors.dsc import DscMf
from airsweeper.detectors.hdlc import TIMINGS, Bits, slices, to_rate
from airsweeper.model import CARRIES, Candidate, Certainty, Evidence, Fact, Span, score_count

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
# A phasing pair has a sentinel outside the seven-bit alphabet. Require
# actual traffic too. Neither the heading nor the end accepts the sentinel.
BODY = re.compile(rb"([^\x00\x0f\x33\x66]+?)\x78\x6c\x5a?\x59{4}")
PHASING = re.compile(rb"\xff{4}")
VALID = np.array([word.bit_count() == 4 for word in range(128)])
MAX_SECONDS = 600
MAX_PHASING_GROUPS = 5 * (MAX_SECONDS // 60)


def checked_bulletins(bits: Bits) -> Iterator[tuple[int, bytes, bytes, int]]:
    """Yield the heading, repaired traffic and end position only after the envelope check."""
    if bits.size < 16 * 14 + 28:
        return
    words = np.zeros(bits.size - 6, dtype=np.uint8)
    for shift in range(7):
        words |= bits[shift : shift + words.size] << shift
    first, repeat = words[:-35], words[35:]
    agree = VALID[first] & (first == repeat)
    repaired = np.where(VALID[first], first, repeat)
    repaired[~VALID[repaired] | (VALID[first] & VALID[repeat] & ~agree)] = 0
    repaired[(first == 0x66) & (repeat == 0x0F)] = 0xFF
    for phase in range(14):
        stream = repaired[phase::14].tobytes()
        for header in HEADER.finditer(stream):
            start = header.start()
            if np.count_nonzero(agree[phase::14][start : start + 16]) < 8:
                continue
            if match := BODY.match(stream, header.end()):
                traffic, groups = PHASING.subn(b"", match[1])
                if traffic and groups <= MAX_PHASING_GROUPS and b"\xff" not in traffic:
                    yield phase + 14 * start, header[0], traffic, phase + 14 * match.end()


def bulletin(bits: Bits) -> bool:
    """Check both copies and the NAVTEX envelope at every bit alignment."""
    return next(checked_bulletins(bits), None) is not None


def decisions(subject: Channel) -> Iterator[tuple[float, Bits]]:
    """Read the same tone pair, timings and polarities for sweep and packet readers."""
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
    for timing, bits in enumerate(slices(low - high, [], 10.0)):
        offset = timing / (TIMINGS * 100)
        yield offset, bits
        yield offset, 1 - bits


class Navtex:
    name = "navtex"
    version = 2
    scope: Literal["channel"] = "channel"
    types = ("navtex",)
    needs = ()
    facts: Mapping[str, Fact] = {"carries": CARRIES}

    def wants(self, candidate: Candidate) -> bool:
        return DscMf().wants(candidate)

    def examine(self, subject: Channel, context: Context) -> Iterable[Evidence]:
        for _, bits in decisions(subject):
            if bulletin(bits):
                yield Evidence(self.name, Certainty.DECODED, score_count(1, 1), {"carries": "data"})
                return


class LongNavtex:
    """Retry sustained signals in narrow recordings without the channel time limit."""

    name = "navtex-long"
    version = 2
    scope: Literal["slice"] = "slice"
    types = Navtex.types
    needs = ()
    facts = Navtex.facts

    def wants(self, candidate: Candidate) -> bool:
        return (
            not candidate.teeth
            and DscMf().wants(candidate)
            and candidate.spans[-1].stop - candidate.spans[0].start > KEEP_S
        )

    def examine(self, subject: SliceSubject, context: Context) -> Iterable[Evidence]:
        # Bound the raw samples read per attempt. Ten minutes at 48 kS/s is
        # under 29 million samples; a wide survey could cost hundreds of millions.
        if not 3200 <= context.rate_hz <= 48_000 or context.seconds <= KEEP_S:
            return
        strongest = sorted(subject.candidates, key=lambda c: -c.snr_db)
        detector = Navtex()
        for candidate in strongest[:4]:
            start = max(0.0, candidate.spans[0].start - 1.0)
            seconds = min(float(MAX_SECONDS), context.seconds - start)
            rate = min(context.rate_hz, 6000)
            width = min(3000, max(400, candidate.width_hz))
            iq = subject.tune(candidate.centre_hz, width, start, seconds, rate)
            times = (Span(start, start + iq.size / rate),)
            noise = subject.survey.noise_density(candidate.low_hz, candidate.high_hz) * width
            channel = Channel(candidate, rate, iq, times, noise)
            for evidence in detector.examine(channel, context):
                yield replace(evidence, candidate=candidate)


DETECTORS = (Navtex(), LongNavtex())
