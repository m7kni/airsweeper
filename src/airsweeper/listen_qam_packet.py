"""Short QAM packet bursts at 10,000 symbols a second in a 12.5 kHz channel.

No published standard describes this format and the maker is unknown. The training,
header, scrambler, byte order and code below were measured on recordings. A burst
starts with a steady carrier, 15 sync symbols and a short steady part. On a data burst, nine
QPSK symbols then give the modulation of the rest and its length.

Every data frame ends with CRC-16/X-25. Only QPSK spreads its bytes over
shortened BCH(127,71) words with primitive polynomial x^7 + x + 1 and roots
a^1 to a^18. Accept up to four repairs per word alone, nine with the CRC.
For the shortest frame, 120 transmitted bits and 56 parity bits, the chance
of an independent random word passing within t errors is
P(t) = sum(comb(120,i) for i in range(t+1)) / 2^56. Including the fallback,
P(4) + (P(9) - P(4)) / 65536 is about 2.52e-9 per attempt.

Keep BCH(127,71)-verified QPSK data bytes and CRC-16/X-25-verified 16QAM and
64QAM data bytes in ``frame_hex`` without assigning them any meaning, because
no published standard describes the format. Filler bursts and failed checks
emit no ``frame_hex``.

The sweep detector imports this module, not the other way round. The harvest compares
the bytes of this file to decide which cuts to read again, so all of the reader is here.
"""

from __future__ import annotations

from binascii import crc_hqx
from collections.abc import Iterator
from dataclasses import dataclass

import numpy as np
from numpy.typing import NDArray
from scipy import signal

NAME = "qam-packet"
VERSION = 4
MODES = ("qam-10000",)

type IQ = NDArray[np.complex128]
type Bits = NDArray[np.uint8]

BAUD = 10_000
SPS = 4
RATE = BAUD * SPS
SYNC = (0, 0, 3, 0, 2, 2, 1, 1, 2, 2, 0, 3, 0, 2, 0)  # quarter turns
QUARTER_TURNS = np.array(SYNC) % 2 == 1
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
CRC_CHECK = "CRC-16/X-25"
QPSK = np.array([[1, 0], [0, 0], [0, 1], [1, 1]], np.uint8)  # by quarter turns
MATCH = 0.8  # share of the training's amplitude that fits
WRONG = 2  # sync symbols. A steady carrier fits most of the training, so they count alone.
SMALLEST = 15  # bytes in the shortest coded frame seen
REPAIRS = 9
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


SCRAMBLER = 1 ^ _scrambler(9 * (511 + 2))


def _times(a: int, b: int) -> int:
    return int(EXP[(LOG[a] + LOG[b]) % 127]) if a and b else 0


def _repair(word: Bits) -> Bits | None:
    """Put up to nine errors right. Index is the power of x."""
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
    # Reject incomplete sets of roots and words outside the code.
    if (
        np.count_nonzero(value == 0) != length
        or np.bitwise_xor.reduce(np.where(fixed, ROOTS, 0), axis=1).any()
    ):
        return None
    return fixed.astype(np.uint8)


def _crc(frame: Bits) -> bool:
    # We pack the first wire bit high for BCH. In this order X-25 is the
    # forward CCITT polynomial with residue 0x1d0f including the two check bytes.
    return crc_hqx(frame.tobytes(), 0xFFFF) == 0x1D0F


def _checked(frame: Bits, size: int) -> tuple[bytes | None, bool]:
    """Repair the interleaved bytes in wire order before checking the trailing CRC."""
    words = -(-size // DEPTH)
    data = size - PARITY * words
    if data < words:
        return None, False
    bits = np.unpackbits(frame[:size, None], axis=1)
    needs_crc = False
    for word in range(words):
        block = np.zeros(127, np.uint8)
        body = bits[word:data:words]
        parity = bits[data + word :: words]
        used = slice(119, 119 - body.size, -1)
        block[used] = body.ravel()
        block[55::-1] = parity.ravel()
        fixed = _repair(block)
        if fixed is None or fixed[120:].any() or fixed[56 : 120 - body.size].any():
            return None, False
        needs_crc |= np.count_nonzero(fixed != block) > 4
        body[:] = fixed[used].reshape(-1, 8)
        parity[:] = fixed[55::-1].reshape(-1, 8)
    frame[:size] = np.packbits(bits)
    passed = frame.size == size + 2 and _crc(frame)
    return (frame[:data].tobytes() if passed or not needs_crc else None), passed


def _qam(symbols: IQ, mode: int) -> Bits:
    """Slice each Gray-labelled axis once, in units of the outer corner."""
    axes = np.column_stack((symbols.real, -symbols.imag)).ravel()
    magnitude = abs(axes)
    labels = [axes > 0, magnitude < (2 / 3 if mode == 1 else 4 / 7)]
    if mode == 2:
        labels.append((magnitude > 2 / 7) & (magnitude < 6 / 7))
    return np.column_stack(labels).astype(np.uint8).ravel()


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
        slope += 0.001 * error
        phase += slope + 0.04 * error
    return np.array(out, np.int64)


def _correlate(samples: IQ, template: IQ) -> IQ:
    """Normalised complex match, ignoring near-silence."""
    power = np.convolve(abs(samples) ** 2, np.ones(template.size), mode="valid")
    floor = max(power.max() * 1e-6, 1e-30)
    total = np.correlate(samples, template, mode="valid")
    return total / np.sqrt(np.maximum(power, floor) * np.sum(abs(template) ** 2))


def _starts(iq: IQ) -> list[tuple[int, float]]:
    """Match the training at the dominant carrier, and use steps for other offsets."""
    wave = signal.oaconvolve(iq, TAPS, mode="same")
    # The steady lead-in gives a narrow peak. One template at this frequency
    # avoids a bank of filters across the channel.
    freq, spectrum = signal.welch(
        wave, RATE, nperseg=min(512, wave.size), noverlap=0, detrend=False, return_onesided=False
    )
    hz = float(freq[np.argmax(spectrum)])
    template = TRAINING * np.exp(2j * np.pi * hz * SYMBOLS / BAUD)
    size = wave.size - (TRAINING.size - 1) * SPS
    fit = np.zeros(size)
    offsets = np.full(size, hz)
    # A second transmitter can be far from that peak. Use the stronger
    # match at each half-symbol, then refine the timing in _burst.
    for phase in range(0, SPS, 2):
        x = wave[phase::SPS]
        coherent = abs(_correlate(x, template))
        coherent[coherent < 0.67] = 0
        steps = _correlate(x[1:] * x[:-1].conj(), STEPS)
        score = abs(steps)
        use = (score >= 0.55) & (coherent == 0)
        score[score < 0.55] = 0
        fit[phase::SPS] = np.maximum(score, coherent)
        offsets[phase::SPS][use] = np.angle(steps[use]) * BAUD / (2 * np.pi)
    peaks, _ = signal.find_peaks(fit, height=0.55, distance=20 * SPS)
    return [(int(p), float(offsets[p])) for p in peaks]


@dataclass(frozen=True, slots=True)
class Burst:
    start: float  # seconds, where the steady carrier begins
    seconds: float
    offset_hz: float
    length: int | None  # bytes before the CRC
    filler: bool
    crc_ok: bool | None
    data: int | None = None  # bytes in a frame that passes the check
    frame: bytes | None = None  # verified bytes in wire order, without parity
    check: str | None = None  # name of the check that passed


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
    if share[row, column] < 0.72:
        return None
    slope = float(SLOPES[column])
    turned = seen[row] * np.exp(-1j * (slope * SYMBOLS + np.angle(fits[row, column])))
    # A mirrored sync differs only at quarter turns. It must fit less well.
    if turned.real[10:25][QUARTER_TURNS].sum() <= 0:
        return None
    wrong = np.count_nonzero(turned.real[10:25] <= abs(turned.imag[10:25]))
    if wrong > 5:
        return None
    weak = share[row, column] < MATCH or wrong > WRONG
    phase = float(np.angle(fits[row, column])) + slope * count
    at = late[row] + SPS * count
    bits = _bits(_turns(_at(head, at + SPS * np.arange(HEADER)), phase, slope))
    mode = 2 * int(bits[0]) + int(bits[1])
    filler = bool(bits[2])
    length = int(bits[3:12] @ (1 << np.arange(9)))
    if mode == 3 or filler != (length == 0) or (filler and mode):
        return None
    per = 2 * mode + 2
    symbols = HEADER + -(-9 * (length + 2) // per)
    level = (abs(fits[row, column]) / TRAINING_POWER) ** 2
    data_at = round(at)
    lead = data_at - (count - 10) * SPS
    # Most bursts end early. If the power stays up, measure again over the
    # longest possible frame so a bad header cannot cut a burst short.
    for span in (max(240, symbols + 32), HEADER + 9 * (511 + 2) // 2 + 32):
        cut = iq[first : start + (count + span) * SPS]
        wave = signal.convolve(cut * np.exp(shift * np.arange(cut.size)), TAPS, mode="same")
        power = np.convolve(abs(wave) ** 2 / level, np.full(SPS, 1 / SPS), mode="same")
        noise = np.convolve(power, np.full(12 * SPS, 1 / (12 * SPS)), mode="valid")
        floor = min(0.6, float(noise.min()))
        end = data_at + _lasting(power[data_at:], floor)
        if end + 16 * SPS < wave.size or first + cut.size == iq.size:
            break
    begin = lead - _lasting(power[:lead][::-1], floor)
    # Nothing protects the header. Trust its length only if the burst lasts as long.
    fits_header = not filler and -3 <= (end - data_at) / SPS - symbols <= SPARE
    data, checked_frame, crc_ok, check = None, None, None, None
    available = min(symbols, int((cut.size - 3 - at) / SPS) + 1)
    if follow and not filler and available >= HEADER and (mode or length >= SMALLEST):
        samples = _at(wave, at + SPS * np.arange(available))
        if mode:
            # Interpolate the training peak. An error of half a frequency
            # step can rotate the last QAM symbols across a decision boundary.
            if 0 < column < SLOPES.size - 1:
                left, peak, right = share[row, column - 1 : column + 2]
                slope += (SLOPES[1] - SLOPES[0]) * (right - left) / (2 * (2 * peak - left - right))
                phase = np.angle(seen[row] @ np.exp(-1j * slope * SYMBOLS)) + slope * count
            carrier = np.exp(1j * (np.pi / 4 - phase - slope * np.arange(available)))
            bits = _qam((samples * carrier)[HEADER:] * np.sqrt(2 / level) / 1.07, mode)
        else:
            bits = _bits(_turns(samples, phase, slope))[2 * HEADER :]
        count_bytes = min(length + 2, bits.size // 9)
        clear = bits[: 9 * count_bytes] ^ SCRAMBLER[: 9 * count_bytes]
        frame = np.packbits(clear.reshape(-1, 9)[:, 1:])
        if mode and available == symbols:
            crc_ok = _crc(frame)
            if crc_ok:
                checked_frame = frame[:length].tobytes()
                data = length
                check = CRC_CHECK
        elif not mode and count_bytes >= length:
            checked_frame, crc_ok = _checked(frame, length)
            if checked_frame is not None:
                data = len(checked_frame)
                check = CHECK
    # For a weaker sync, require a plausible header or a passing code.
    if weak and not (data or fits_header or filler):
        return None
    offset = hz + slope * BAUD / (2 * np.pi)
    return Burst(
        (first + begin) / RATE,
        (end - begin) / RATE,
        offset,
        length if data or fits_header else None,
        filler,
        crc_ok,
        data,
        checked_frame,
        check,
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
            if burst.filler:
                fields["filler"] = True
            if burst.crc_ok is not None:
                fields["crc_ok"] = burst.crc_ok
            if burst.length is not None:
                fields["length"] = burst.length
            if burst.data is None or burst.frame is None:
                yield at, None, {"certainty": "measured", **fields}
            else:
                yield (
                    at,
                    burst.check or CHECK,
                    {**fields, "data_bytes": burst.data, "frame_hex": burst.frame.hex()},
                )
