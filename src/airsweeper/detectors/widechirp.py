"""LoRa SF5, threefold sweep. Framing per Semtech AN1200.22 and Xu et al. (2022).

The nonstandard profile has a 125 kHz chip clock but sweeps 375 kHz in
256 us. Locate the turn at the sweep rate, then match cyclic shifts of
its measured preamble at twice that rate. Cubing an ordinary SF5 signal
triples the sweep without changing the symbol clock.

False matches: in white complex Gaussian noise at that rate the fraction
of power in any fixed unit projection has tail (1-x)^95 for 96 samples.
Require at least 18% in each of eight disjoint windows (six up and two
down). Even allowing all 192 half-bin choices independently per window,
the union bound for 2^64 possible aligned starts across a recording is
2^64 * (192 * 0.82^95)^8 < 1e-27. This ignores all framing and check
bits and assumes neither independence between starts nor between bins.
It is a noise model, not a bound on structured interference.
"""

from binascii import crc_hqx
from collections.abc import Iterable, Mapping
from typing import Literal

import numpy as np
from numpy.typing import NDArray
from scipy import fft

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


def _clock(grid: NDArray, turn: int) -> int | None:
    """Resolve grid rounding with the pilots alone, before looking at any data."""
    for _ in range(2):
        if turn < 8 * SIZE or turn + 2 * SIZE > grid.size:
            return None
        up, power = lora._lines(grid[turn - 8 * SIZE : turn - 2 * SIZE], DOWN)
        down, falling = lora._lines(grid[turn : turn + 2 * SIZE], UP)
        if min(power) < MIN_SHARE or min(falling) < MIN_SHARE:
            return None
        carrier = int(up[0])
        if np.any(abs(lora._apart(up, carrier, 192)) > 1):
            return None
        error = lora._apart(down, carrier, 192)
        if np.all(abs(error) <= 2):
            return turn
        # Shifting one sample closes four half-bins of timing error.
        if np.any(abs(error) > 6):
            return None
        turn += int(np.sign(error.sum()))
    return None


def _frame(iq: NDArray, turn: int) -> int | None:
    """Turn is in sweep-rate samples. Retain both phases for symbol decisions."""
    width = 2 * SIZE
    start = 2 * turn + 2 * width + width // 4
    count = min(130, (iq.size - start) // width)
    if count < 50:
        return None
    lead = iq[2 * turn - 8 * width : 2 * turn].reshape(8, width)
    pre = lead[:6]

    # Phase advance between repetitions measures the fractional carrier bin.
    # An integer bin adds only a constant phase to a cyclic shift. Remove
    # the fractional part before wrapping so the two halves add coherently.
    advance = np.angle(np.vdot(pre[:-1], pre[1:]))
    phase = np.exp(-1j * advance * np.arange(6 * width) / width).astype(np.complex64)
    phase = phase.reshape(6, width)
    reference = (pre * phase).mean(axis=0)
    # A simultaneous ordinary chirp can repeat in the same preamble.
    # Smooth the measured phase and amplitude along the threefold slope:
    # a different slope spreads over many bins after dechirping.
    ramp = np.arange(width) / 2 + 0.5
    ideal = np.exp(1j * np.pi * (ramp * ramp / SIZE - ramp)).astype(np.complex64)
    envelope = fft.fft(reference * ideal.conj())
    centre = int(np.argmax(abs(envelope)))
    envelope[abs(lora._apart(np.arange(width), centre, width)) > 6] = 0
    reference = ideal * fft.ifft(envelope)
    data = iq[start : start + count * width].reshape(count, width)
    rows = np.vstack((lead[6:], data)) * phase[0]
    # Three sweep bins per chip, sampled twice. Positive shifts advance
    # the reference. Evaluate exactly 32 positions, never retry a runner-up.
    corr = fft.ifft(fft.fft(reference) * fft.fft(rows, axis=1).conj(), axis=1)[:, ::6]
    scores = abs(corr) ** 2
    symbols = np.argmax(scores, axis=1)
    if symbols[:4].tolist() != [8, 16, 1, 1]:
        return None
    length = _checked(symbols[4:])
    if length is None:
        return None
    used = 52 if length == 16 else 132
    energy = np.sum(abs(rows[:used]) ** 2, axis=1) * np.sum(abs(reference) ** 2)
    peaks = scores[:used].max(axis=1)
    if np.any(peaks <= 0.09 * energy) or np.any((scores[:used] == peaks[:, None]).sum(axis=1) != 1):
        return None
    # Opposite slopes cancel the residual timing error. Use both phases
    # here: at the sweep rate a carrier outside the cut can wrap around.
    up, _ = lora._lines(pre.ravel(), ideal.conj())
    down, _ = lora._lines(iq[2 * turn : 2 * turn + 2 * width], ideal)
    coarse = (
        np.median(lora._apart(up, 0, 2 * width)) + np.median(lora._apart(down, 0, 2 * width))
    ) / 4
    # A simultaneous neighbour contributes its own phase advance to the
    # unfiltered preamble. Measure only the component matching the checked
    # reference, removing the within-symbol correction from the template.
    pilots = pre @ (reference.conj() * phase[0])
    fraction = float(np.angle(np.vdot(pilots[:-1], pilots[1:]))) / (2 * np.pi)
    offset = (round(coarse - fraction) + fraction) * SWEEP / SIZE
    return round(offset)


def _search(iq: NDArray) -> Iterable[int]:
    # One whole grid window lies inside the two down-chirps. Four symbols
    # earlier we are still inside the unshifted preamble. Timing shifts the
    # two tones in opposite directions, carrier error moves them together.
    grid = iq[::2]
    up, power = lora._lines(grid, DOWN)
    down, falling = lora._lines(grid, UP)
    for i in np.flatnonzero((power[:-4] >= MIN_SHARE) & (falling[4:] >= MIN_SHARE)) + 4:
        slip = round(int((up[i - 4] - down[i]) % 192) / 4)
        for offset in (slip, slip + SIZE // 2):
            turn = _clock(grid, int(i) * SIZE - offset)
            if turn is not None and (carrier := _frame(iq, turn)) is not None:
                yield carrier


class WideChirp:
    name = "widechirp"
    version = 3
    scope: Literal["channel"] = "channel"
    types = ("image",)
    needs: tuple[str, ...] = ()
    facts: Mapping[str, Fact] = {
        "order": Fact("", 3, 3),
        "measured_frequency_hz": Fact("Hz"),
    }

    def wants(self, candidate: Candidate) -> bool:
        return 200_000 <= candidate.width_hz <= 650_000 and candidate.longest_s >= 0.004

    def examine(self, subject: Channel, context: Context) -> Iterable[Evidence]:
        if subject.rate_hz < SWEEP:
            return
        # Survey edges can be early or late. Search the padded continuous
        # cuts, never splice a frame across a gap. Bound temporary FFTs and
        # overlap chunks by more than the longest supported frame.
        chunk = subject.rate_hz // 4
        overlap = subject.rate_hz // 25
        for piece in subject.pieces:
            for begin in range(piece.start, piece.stop, chunk):
                stop = min(piece.stop, begin + chunk + overlap)
                iq = lora._chips(subject.iq[begin:stop], subject.rate_hz, 2 * SWEEP, 2 * SWEEP)
                for sign in (1, -1):
                    # Conjugation reverses both the chirp and the carrier offset.
                    for offset in _search(iq if sign == 1 else iq.conj()):
                        hz = round(subject.centre_hz + sign * offset)
                        yield Evidence(
                            "image",
                            Certainty.MEASURED,
                            1.0,
                            {"order": 3, "measured_frequency_hz": hz},
                        )
                        return


DETECTORS = (WideChirp(),)
