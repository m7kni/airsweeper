"""Short QAM packet bursts at 10,000 symbols a second in a 12.5 kHz channel.

No published standard describes this format and the maker is unknown. The training,
header, scrambler, byte order and code below were measured on recordings. A burst
starts with a steady carrier, 15 sync symbols and a short steady part. Nine QPSK
symbols then give the modulation of the rest and its length.

Only QPSK frames carry a code that can be checked: bytes are spread over codewords
of a shortened binary BCH(127,71) code. It has the primitive polynomial x^7 + x + 1
and the roots a^1 to a^18, so it could correct nine errors. This reader accepts four.
A random word then passes about once in 10^10. Frames in 16QAM and 64QAM have no
known check, so they are only measured.

The contents are discarded. They look like whole cipher blocks and nothing in them
is interpreted. Of the header only the length leaves this module.

The sweep detector imports this module, not the other way round. The harvest compares
the bytes of this file to decide which cuts to read again, so all of the reader is here.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass

import numpy as np
from numpy.typing import NDArray
from scipy import signal

NAME = "qam-packet"
VERSION = 1
MODES = ("qam-10000",)

type IQ = NDArray[np.complex128]
type Bits = NDArray[np.uint8]

BAUD = 10_000
SPS = 4
RATE = BAUD * SPS
SYNC = (0, 0, 3, 0, 2, 2, 1, 1, 2, 2, 0, 3, 0, 2, 0)  # quarter turns
TRAINING = np.concatenate(
    [np.full(10, 1.07), 0.76 * 1j ** np.array(SYNC), np.full(11, 1.07), np.full(4, 0.48)]
)
STEPS = TRAINING[1:] * TRAINING[:-1].conj()
TRAINING_CONJ = TRAINING.conj()
TRAINING_POWER = np.sum(abs(TRAINING) ** 2)
SYMBOLS = np.arange(TRAINING.size)
SLOPES = np.linspace(-0.08, 0.08, 33)  # radians a symbol, up to 127 Hz
ROTATIONS = np.exp(-1j * np.outer(SYMBOLS, SLOPES))
HEADER = 9
FRONT = 64 * SPS  # samples kept before the training, for the steady carrier
SPARE = 12  # symbols that a burst may last beyond its header's length
SHORTEST = 0.008  # seconds
CHECK = "BCH(127,71)"
QPSK = np.array([[1, 0], [0, 0], [0, 1], [1, 1]], np.uint8)  # by quarter turns
MATCH = 0.8  # share of the training's amplitude that fits
WRONG = 2  # sync symbols. A steady carrier fits most of the training, so they count alone.
SMALLEST = 15  # bytes in the shortest coded frame seen
REPAIRS = 4
PARITY = 7  # bytes in each codeword
DEPTH = 15  # most bytes in each codeword


def _powers() -> tuple[NDArray[np.int64], NDArray[np.int64]]:
    exp, log = np.zeros(127, np.int64), np.zeros(128, np.int64)
    value = 1
    for power in range(127):
        exp[power], log[value] = value, power
        value <<= 1
        if value & 128:
            value ^= 0b10000011
    return exp, log


EXP, LOG = _powers()
ROOTS = EXP[np.outer(np.arange(1, 19), np.arange(127)) % 127]  # one row for each root


def _matched() -> NDArray[np.float64]:
    """Root raised cosine with 0.3 roll-off, by its spectrum."""
    f = np.linspace(0, RATE / 2, 513)
    edge = np.clip((f / BAUD - 0.5) / 0.3 + 0.5, 0, 1)
    return signal.firwin2(12 * SPS + 1, f, np.cos(np.pi / 2 * edge), fs=RATE)


TAPS = _matched()


def _scrambler(size: int) -> Bits:
    """x^17 + x^12 + 1 from a register of ones, started after the header."""
    register = [1] * 17
    for _ in range(size):
        register.append(register[-12] ^ register[-17])
    return np.array(register[17:], np.uint8)


SCRAMBLER = _scrambler(9 * 511)


def _times(a: int, b: int) -> int:
    return int(EXP[(LOG[a] + LOG[b]) % 127]) if a and b else 0


def _repair(word: Bits) -> Bits | None:
    """Put up to four errors right. Index is the power of x."""
    found = np.bitwise_xor.reduce(np.where(word, ROOTS, 0), axis=1).tolist()
    if not any(found):
        return word
    locator, before = [1], [1]
    length, gap, last = 0, 1, 1
    for step in range(2 * REPAIRS):  # Berlekamp and Massey
        miss = found[step]
        for i in range(1, min(length, len(locator) - 1) + 1):
            miss ^= _times(locator[i], found[step - i])
        if not miss:
            gap += 1
            continue
        factor = _times(miss, int(EXP[-LOG[last] % 127]))
        shifted = [0] * gap + [_times(factor, c) for c in before]
        size = max(len(locator), len(shifted))
        old = locator + [0] * (size - len(locator))
        new = [a ^ b for a, b in zip(old, shifted + [0] * (size - len(shifted)), strict=True)]
        if 2 * length <= step:
            before, last, gap, length = locator, miss, 1, step + 1 - length
        else:
            gap += 1
        locator = new
    if length > REPAIRS:
        return None
    value = np.zeros(127, np.int64)
    places = np.arange(127)
    for i, c in enumerate(locator):
        if c:
            value ^= EXP[(LOG[c] - i * places) % 127]
    fixed = word ^ (value == 0)
    # The other ten roots were not used above. They must agree as well.
    if np.bitwise_xor.reduce(np.where(fixed, ROOTS, 0), axis=1).any():
        return None
    return fixed.astype(np.uint8)


def _checked(coded: NDArray[np.uint8]) -> int:
    """Data bytes in a frame, or 0 unless every codeword passes."""
    words = -(-coded.size // DEPTH)
    data = coded.size - PARITY * words
    if data < words:
        return 0
    bits = np.unpackbits(coded[:, None], axis=1)
    for word in range(words):
        block = np.ones(127, np.uint8)  # unused places hold ones
        body = bits[word:data:words].ravel()
        used = np.arange(119, 119 - body.size, -1)
        block[used] = body
        block[55::-1] = bits[data + word :: words].ravel()
        fixed = _repair(block)
        if fixed is None or not fixed[np.r_[56 : 120 - body.size, 120:127]].all():
            return 0
    return data


def _at(iq: IQ, positions: NDArray[np.float64]) -> IQ:
    """Four-point cubic interpolation. Positions must lie inside iq."""
    i = np.clip(np.floor(positions).astype(np.int64), 1, iq.size - 3)
    m = positions - i
    a, b, c, d = iq[i - 1], iq[i], iq[i + 1], iq[i + 2]
    return b + 0.5 * m * (c - a + m * (2 * a - 5 * b + 4 * c - d + m * (3 * (b - c) + d - a)))


def _bits(turns: NDArray[np.int64]) -> Bits:
    return QPSK[turns % 4].ravel()


def _turns(symbols: IQ, phase: float, slope: float) -> NDArray[np.int64]:
    """Follow the carrier through QPSK symbols."""
    out = []
    for value in np.angle(symbols).tolist():
        turn = (value - phase) / (np.pi / 2)
        nearest = round(turn)
        out.append(nearest)
        error = (turn - nearest) * (np.pi / 2)
        slope += 0.004 * error
        phase += slope + 0.12 * error
    return np.array(out, np.int64)


def _starts(iq: IQ) -> list[tuple[int, float]]:
    """Where the training may begin, and its frequency. Uses only changes from symbol to symbol."""
    wave = signal.oaconvolve(iq, TAPS, mode="same")
    change = wave[SPS:] * wave[:-SPS].conj()
    comb = np.zeros((STEPS.size - 1) * SPS + 1, complex)
    comb[::SPS] = STEPS
    if change.size < comb.size:
        return []
    total = signal.oaconvolve(change, comb[::-1].conj(), mode="valid")
    power = signal.oaconvolve(abs(change) ** 2, (comb != 0)[::-1].astype(float), mode="valid")
    floor = 1e-6 * float(power.max())
    fit = abs(total) / np.sqrt(np.maximum(power, floor) * np.sum(abs(STEPS) ** 2))
    peaks, _ = signal.find_peaks(fit, height=0.55, distance=20 * SPS)
    return [(int(p), float(np.angle(total[p])) * BAUD / (2 * np.pi)) for p in peaks]


@dataclass(frozen=True, slots=True)
class Burst:
    start: float  # seconds, where the steady carrier begins
    seconds: float
    offset_hz: float
    length: int | None  # from the header: twice the bytes sent, or 1 in the shortest bursts
    data: int | None = None  # bytes in a frame that passes the check


def _lasting(power: NDArray[np.float64], floor: float) -> int:
    """Samples from the start of power until the burst leaves the air."""
    size = 12 * SPS
    if power.size < size:
        return power.size
    means = np.convolve(power, np.full(size, 1 / size), mode="valid")
    quiet = np.flatnonzero(means < floor + 0.2)
    stop = int(quiet[0]) + size if quiet.size else power.size
    # The best place for one step down, which single quiet or loud symbols do not move.
    # Smoothing puts it one sample late.
    return int(np.argmax(np.cumsum(power[:stop] - floor - 0.25)))


def _burst(iq: IQ, start: int, hz: float, *, follow: bool) -> Burst | None:
    first = max(0, start - FRONT)
    # Most peaks on a carrier fail the training or header. Only shift the
    # samples needed for those tests, with the same phase origin as the burst.
    count = TRAINING.size
    shift = -2j * np.pi * hz / RATE
    head = iq[first : start + (count + HEADER + 10) * SPS]
    head = signal.convolve(head * np.exp(shift * np.arange(head.size)), TAPS, mode="same")
    late = np.arange(-4, 4.1, 0.5) + start - first
    late = late[(late >= 1) & (late + (count + HEADER) * SPS < head.size - 3)]
    if not late.size:
        return None
    seen = _at(head, late[:, None] + SPS * SYMBOLS) * TRAINING_CONJ
    size = np.sqrt((abs(seen / TRAINING_CONJ) ** 2).sum(axis=1) * TRAINING_POWER)
    fits = seen @ ROTATIONS
    share = abs(fits) / np.maximum(size, 1e-30)[:, None]
    row, column = np.unravel_index(int(np.argmax(share)), share.shape)
    if share[row, column] < MATCH:
        return None
    slope = float(SLOPES[column])
    turned = seen[row] * np.exp(-1j * (slope * SYMBOLS + np.angle(fits[row, column])))
    if np.count_nonzero(turned.real[10:25] <= abs(turned.imag[10:25])) > WRONG:
        return None
    phase = float(np.angle(fits[row, column])) + slope * count
    at = late[row] + SPS * count
    bits = _bits(_turns(_at(head, at + SPS * np.arange(HEADER)), phase, slope))
    mode = 2 * int(bits[0]) + int(bits[1])
    length = int(bits[2:12] @ (1 << np.arange(10)))
    if mode == 3 or not (length == 1 or (length and length % 2 == 0)):
        return None
    coded = length // 2
    symbols = HEADER + -(-9 * coded // (2 * mode + 2)) if coded else 0
    cut = iq[first : start + (count + HEADER + 9 * 511 // 2 + SPARE + 10) * SPS]
    cut = cut * np.exp(shift * np.arange(cut.size))
    wave = signal.oaconvolve(cut, TAPS, mode="same")
    level = (abs(fits[row, column]) / TRAINING_POWER) ** 2
    power = np.convolve(abs(wave) ** 2 / level, np.full(SPS, 1 / SPS), mode="same")
    noise = np.convolve(power, np.full(12 * SPS, 1 / (12 * SPS)), mode="valid")
    floor = min(0.6, float(noise.min()))
    data_at = round(at)
    lead = data_at - (count - 10) * SPS
    begin = lead - _lasting(power[:lead][::-1], floor)
    end = data_at + _lasting(power[data_at:], floor)
    # Nothing protects the header. Trust its length only if the burst lasts as long.
    fits_header = length == 1 or -3 <= (end - data_at) / SPS - symbols <= SPARE
    data = None
    if not mode and coded >= SMALLEST and follow and at + SPS * symbols < cut.size - 3:
        bits = _bits(_turns(_at(wave, at + SPS * np.arange(symbols)), phase, slope))
        clear = bits[2 * HEADER :][: 9 * coded] ^ SCRAMBLER[: 9 * coded]
        # Each byte follows one constant bit, which the code does not cover.
        data = _checked(np.packbits(clear.reshape(-1, 9)[:, 1:], axis=1).ravel()) or None
    offset = hz + slope * BAUD / (2 * np.pi)
    return Burst(
        (first + begin) / RATE,
        (end - begin) / RATE,
        offset,
        length if data or fits_header else None,
        data,
    )


def bursts(iq: NDArray[np.complexfloating], rate: int, limit: int | None = None) -> Iterator[Burst]:
    """Every burst in one continuous channel. limit is the number of frames to check."""
    if rate < 16_000 or iq.size < SHORTEST * rate:
        return
    divisor = int(np.gcd(RATE, rate))
    x = signal.resample_poly(iq, RATE // divisor, rate // divisor).astype(np.complex128)
    passed = 0
    for start, hz in _starts(x):
        burst = _burst(x, start, hz, follow=limit is None or passed < limit)
        if burst:
            passed += burst.data is not None
            yield burst


def read(iq, rate, mode):
    """One row for each burst. Only a frame that passes its code comes with a check."""
    if mode not in MODES:
        raise ValueError("unknown QAM packet mode")
    # A minute at a time would hold several copies of the channel at a higher rate.
    step = 10 * rate
    for base in range(0, len(iq), step):
        first = max(0, base - rate // 20)
        for burst in bursts(iq[first : base + step + rate // 2], rate):
            at = first / rate + burst.start
            if not base <= at * rate < base + step:
                continue
            fields = {
                "modulation": "QAM",
                "symbol_rate": BAUD,
                "duration_s": round(burst.seconds, 4),  # to the nearest symbol
                "offset_hz": round(burst.offset_hz),
            }
            if burst.length is not None:
                fields["length"] = burst.length
            if burst.data is None:
                yield at, None, {"certainty": "measured", **fields}
            else:
                yield at, CHECK, {**fields, "data_bytes": burst.data}
