"""LoRa SF5, threefold sweep. Framing per Semtech AN1200.22 and Xu et al. (2022).

The nonstandard profile has a 125 kHz chip clock but sweeps 375 kHz in
256 us. Sampling at the sweep rate folds each cyclic shift onto one tone,
three bins per chip. This says nothing about the cause of the wider sweep.

False matches: in white complex Gaussian noise at that rate the fraction
of power in any fixed unit projection has tail (1-x)^95 for 96 samples.
Require at least 18% in each of ten disjoint windows (six up, two sync,
two down). Even allowing all 192 half-bin choices independently per window,
the union bound for 2^64 possible aligned starts across a recording is
2^64 * (192 * 0.82^95)^10 < 1e-39. This ignores all framing and check
bits and assumes neither independence between starts nor between bins.
It is a noise model, not a bound on structured interference.
"""

from binascii import crc_hqx
from collections.abc import Iterable, Mapping
from typing import Literal

import numpy as np
from numpy.typing import NDArray

from airsweeper.channel import Channel
from airsweeper.detectors import lora
from airsweeper.detectors.base import Context
from airsweeper.model import Candidate, Certainty, Evidence, Fact

SWEEP = 375_000
SIZE = 96
UP, DOWN = lora._chirps(SIZE)
MIN_SHARE = 0.18


def _words(lines: NDArray) -> list[int]:
    """Undo full-rate SF5 mapping and diagonal interleaving, without correction."""
    values = (lines - 1) % 32
    gray = values ^ (values >> 1)
    return [sum(((int(v) >> ((i - j) % 5)) & 1) << j for j, v in enumerate(gray)) for i in range(5)]


def _checked(lines: NDArray) -> int | None:
    # Reject any syndrome *before* the ordinary header reader could repair it.
    if any(
        (word & mask).bit_count() % 2
        for word in _words(lines[:8])
        for mask in (0x17, 0x2E, 0x4B, 0x8D)
    ):
        return None
    header = lora._header(lines[:8], 5)
    if header not in ((16, 1, True), (57, 1, True)):
        return None
    length = header[0]
    count = 5 * ((2 * (length + 2) + 4) // 5)
    if len(lines) < 8 + count:
        return None
    words = [word for block in lines[8 : 8 + count].reshape(-1, 5) for word in _words(block)]
    if any(word.bit_count() % 2 for word in words):
        return None
    # Stream dewhitened octets into the PHY check. Never retain a message.
    state, check = 255, 0
    for i in range(length + 2):
        value = (words[2 * i] & 15) | ((words[2 * i + 1] & 15) << 4)
        if i < length:
            value ^= state
            state = ((state << 1) & 255) | ((state & 0xB8).bit_count() & 1)
        if i < length - 2:
            check = crc_hqx(bytes([value]), check)
        elif i < length:
            check ^= value << (8 if i == length - 2 else 0)
        else:
            check ^= value << (8 if i == length + 1 else 0)
    return length if check == 0 else None


def _frame(iq: NDArray, turn: int) -> int | None:
    """Check both falling chirps against the rising ones' carrier and symbol clock."""
    if turn < 8 * SIZE:
        return None
    up, power = lora._lines(iq[turn - 8 * SIZE : turn], DOWN)
    down, falling = lora._lines(iq[turn : turn + 2 * SIZE], UP)
    if len(down) != 2 or min(power) < MIN_SHARE or min(falling) < MIN_SHARE:
        return None
    # Half-bin units. Allow half a sample of timing error in either direction.
    carrier = int(up[0])
    expected = [0] * 6 + [48, 96]
    if np.any(abs(lora._apart(up - expected, carrier, 192)) > 1):
        return None
    if np.any(abs(lora._apart(down, carrier, 192)) > 2):
        return None
    start = turn + 2 * SIZE + SIZE // 4
    # Two extra reference chirps for short factors, eight header symbols,
    # then at most 24 blocks of five symbols for 57 bytes and their CRC.
    data, share = lora._lines(iq[start : start + 130 * SIZE], DOWN)
    if len(data) < 50 or np.any(abs(lora._apart(data[:2], carrier, 192)) > 1):
        return None
    offsets = (data - carrier) % 192
    symbols = ((offsets + 3) // 6) % 32
    length = _checked(symbols[2:])
    if length is None:
        return None
    used = 50 if length == 16 else 130
    # Adjacent positions are six half-bins apart. Reject ties, including
    # those caused by interference, rather than trying alternative symbols.
    if np.any(share[:used] < 0.09) or np.any(offsets[:used] % 6 == 3):
        return None
    return length


def _search(iq: NDArray) -> int | None:
    # One whole grid window lies inside the two down-chirps. Four symbols
    # earlier we are still inside the unshifted preamble. Timing shifts the
    # two tones in opposite directions, carrier error moves them together.
    grid = iq[: 60 * SIZE]
    up, power = lora._lines(grid, DOWN)
    down, falling = lora._lines(grid, UP)
    for i in np.flatnonzero((power[:-4] >= MIN_SHARE) & (falling[4:] >= MIN_SHARE)) + 4:
        slip = round(int((up[i - 4] - down[i]) % 192) / 4)
        for offset in (slip, slip + SIZE // 2):
            if length := _frame(iq, int(i) * SIZE - offset):
                return length
    return None


class WideChirp:
    name = "widechirp"
    version = 1
    scope: Literal["channel"] = "channel"
    types = ("lora-sf5-threefold",)
    needs: tuple[str, ...] = ()
    facts: Mapping[str, Fact] = {
        "factor": Fact("", 5, 5),
        "clock": Fact("Hz", 125_000, 125_000),
        "sweep": Fact("Hz", SWEEP, SWEEP),
        "payload_bytes": Fact("bytes", 16, 57),
        "checks_passed": Fact(flag=True),
    }

    def wants(self, candidate: Candidate) -> bool:
        return 200_000 <= candidate.width_hz <= 650_000 and candidate.longest_s >= 0.004

    def examine(self, subject: Channel, context: Context) -> Iterable[Evidence]:
        if subject.rate_hz < SWEEP:
            return
        for start in lora._starts(subject):
            for piece in subject.pieces:
                if piece.start <= start < piece.stop:
                    begin = max(piece.start, start - subject.rate_hz // 250)
                    iq = lora._chips(
                        subject.iq[begin : piece.stop], subject.rate_hz, SWEEP, 194 * SIZE
                    )
                    if length := _search(iq):
                        yield Evidence(
                            self.types[0],
                            Certainty.DECODED,
                            1.0,
                            {
                                "factor": 5,
                                "clock": 125_000,
                                "sweep": SWEEP,
                                "payload_bytes": length,
                                "checks_passed": True,
                            },
                        )
                        return
                    break


DETECTORS = (WideChirp(),)
