"""Read DVB-T transmission parameters only. ETSI EN 300 744 §§4.5-4.6."""

from dataclasses import dataclass
from math import gcd

import numpy as np
from numpy.typing import NDArray
from scipy import fft, signal

# Table 8 repeats the 2K pilot grid four times in 8K.
_TONES = np.array(
    [34, 50, 209, 346, 413, 569, 595, 688, 790, 901, 1073, 1219, 1262, 1286, 1469, 1594, 1687]
)
# Table 7, with the final edge shared by successive segments.
_PILOTS = np.array(
    [
        0,
        48,
        54,
        87,
        141,
        156,
        192,
        201,
        255,
        279,
        282,
        333,
        432,
        450,
        483,
        525,
        531,
        618,
        636,
        714,
        759,
        765,
        780,
        804,
        873,
        888,
        918,
        939,
        942,
        969,
        984,
        1050,
        1101,
        1107,
        1110,
        1137,
        1140,
        1146,
        1206,
        1269,
        1323,
        1377,
        1491,
        1683,
    ]
)
_RATES = ("1/2", "2/3", "3/4", "5/6", "7/8")
_CONSTELLATIONS = {0: "QPSK", 1: "16-QAM", 2: "64-QAM"}
_HIERARCHY = (0, 1, 2, 4)  # Table 14a alpha, independent of the interleaver bit.
_GUARDS = (32, 16, 8, 4)
_SYMBOL_LIMIT = 320


@dataclass(frozen=True, slots=True)
class Signalling:
    mode: str
    guard: int
    code_rate: str
    cell: int | None
    blocks: int
    constellation: str | None = None
    hierarchy: int | None = None
    lp_code_rate: str | None = None


def _blocks(bits: str, mode: str, guard: int) -> Signalling | None:
    frames: dict[int, str] = {}
    for sync in ("0011010111101110", "1100101000010001"):
        i = bits.find(sync)
        while 0 <= i <= len(bits) - 67:
            frame = bits[i : i + 67]
            if (
                int(frame[16:22], 2) in (23, 31, 33)
                and frame[23] == sync[0]
                and int(frame[29:32], 2) < len(_RATES)
                and (32 >> int(frame[35:37], 2)) == guard
                and int(frame[37:39], 2) == int(mode == "8k")
            ):
                word = int(frame, 2)
                while word.bit_length() > 14:
                    word ^= 0x4377 << (word.bit_length() - 15)
                if word == 0:
                    frames[i] = frame
            i = bits.find(sync, i + 1)
    if not frames:
        return None
    first = frames[min(frames)]
    cell = None
    for i, frame in frames.items():
        other = frames.get(i + 68)
        if (
            other
            and frame[23] == "0"
            and int(frame[16:22], 2) >= 31
            and int(other[22:24], 2) == int(frame[22:24], 2) + 1
            and frame[16:22] == other[16:22]
            and frame[24:39] == other[24:39] == first[24:39]
        ):
            cell = int(frame[39:47] + other[39:47], 2)
            break
    hierarchy = _HIERARCHY[int(first[26:29], 2) & 3]
    lp = int(first[32:35], 2)
    return Signalling(
        mode,
        guard,
        _RATES[int(first[29:32], 2)],
        cell,
        len(frames),
        _CONSTELLATIONS.get(int(first[24:26], 2)),
        hierarchy,
        _RATES[lp] if hierarchy and lp < len(_RATES) else None,
    )


def _length(rate_hz: float, repeats: int, bandwidth_mhz: int) -> int:
    length = rate_hz * repeats * 1792e-6 / bandwidth_mhz
    n = round(length)
    return n if abs(n - length) <= 1e-5 else 0


def _prefix_windows(folded: NDArray, g: int) -> NDArray:
    sums = np.cumsum(np.r_[0, folded, folded[:g]])
    return sums[g:] - sums[:-g]


def _prefix_offset(
    products: NDArray[np.complex64], n: int, g: int, *, screen_noise: bool
) -> int | None:
    step = n + g
    count = min(len(products), step * _SYMBOL_LIMIT - n) // step
    rows = products[: count * step].reshape(count, step)
    folded = rows.mean(axis=0)
    windows = _prefix_windows(folded, g)
    magnitudes = abs(windows)
    peak = int(np.argmax(magnitudes))
    if screen_noise:
        # A coherent prefix adds in both alternating sets of rows, even if it
        # only fills part of the slice. Subtract the full fold from the even
        # fold to estimate the noise at the same lag and guard width, including
        # coloured noise. Let any peak above the noise range reach TPS checks.
        residual = _prefix_windows(rows[::2].mean(axis=0) - folded, g)[:-1]
        noise_rms = np.sqrt(np.vdot(residual, residual).real / step)
        if magnitudes[peak] <= 3.5 * noise_rms:
            return None
    return (peak + 3 * g // 4) % step


def search(iq: NDArray[np.complex64], rate_hz: float) -> Signalling | None:
    """Search an 8 MHz multiplex in harvest order, sharing prefix work across guards."""
    # Harvest may keep an arbitrary whole-kS/s input. Resample only when that
    # clock cannot place every 2k/8k symbol and guard on a whole sample.
    n_2k = _length(rate_hz, 1, 8)
    if rate_hz >= 8_000_000 and (not n_2k or n_2k % 32):
        rate = round(rate_hz)
        common = gcd(rate, 8_000_000)
        iq = signal.resample_poly(iq[: round(rate * 0.320)], 8_000_000 // common, rate // common)
        rate_hz = 8_000_000
    for mode, repeats in (("8k", 4), ("2k", 1)):
        n = _length(rate_hz, repeats, 8)
        guards = [
            guard
            for guard in _GUARDS
            if n >= guard and n % guard == 0 and len(iq) - n >= 67 * (n + n // guard)
        ]
        if not guards:
            continue
        # One lag per mode. Each guard still uses its own symbol spacing and window.
        x = iq[: (n + n // guards[-1]) * _SYMBOL_LIMIT]
        products = x[n:] * x[:-n].conj()
        for guard in guards:
            step = n + n // guard
            start = _prefix_offset(products, n, n // guard, screen_noise=True)
            if start is None:
                continue
            if result := _read(iq[: step * _SYMBOL_LIMIT], rate_hz, mode, guard, n, start):
                return result
    return None


def read(
    iq: NDArray[np.complex64],
    rate_hz: float,
    mode: str,
    guard: int,
    *,
    bandwidth_mhz: int = 8,
    offset_hz: float | None = None,
    within_hz: tuple[float, float] | None = None,
) -> Signalling | None:
    """Use the measured mode and guard. A known offset selects one partial multiplex."""
    if mode not in ("2k", "8k") or guard not in _GUARDS or bandwidth_mhz not in (7, 8):
        raise ValueError("unsupported DVB-T parameters")
    n = _length(rate_hz, 4 if mode == "8k" else 1, bandwidth_mhz)
    if n < guard or n % guard:
        return None
    step = n + n // guard
    if len(iq) - n < 67 * step:
        return None
    x = iq[: step * _SYMBOL_LIMIT]
    products = x[n:] * x[:-n].conj()
    start = _prefix_offset(products, n, n // guard, screen_noise=False)
    assert start is not None
    return _read(x, rate_hz, mode, guard, n, start, bandwidth_mhz, offset_hz, within_hz)


def _read(
    x: NDArray[np.complex64],
    rate_hz: float,
    mode: str,
    guard: int,
    n: int,
    start: int,
    bandwidth_mhz: int = 8,
    offset_hz: float | None = None,
    within_hz: tuple[float, float] | None = None,
) -> Signalling | None:
    repeats = 4 if mode == "8k" else 1
    step = n + n // guard
    symbols = np.lib.stride_tricks.sliding_window_view(x[start:], n)[::step]
    spectrum = fft.fft(symbols)
    tones = np.concatenate([_TONES + 1704 * k for k in range(repeats)]) - 852 * repeats
    # TPS tones keep the same phase modulo pi across symbols. Rank possible
    # centres by agreement with that pattern, without consulting a band plan.
    differential = None
    if offset_hz is None:
        differential = spectrum[1:] * spectrum[:-1].conj()
        magnitude = abs(differential)
        stable = abs((differential * differential).sum(axis=0)) / (
            np.sum(magnitude**2, axis=0) + 1e-20
        )
        score = np.zeros(n + 1704 * repeats)
        # Subtract the noise contribution. Otherwise a full noise grid can
        # outrank a short fragment with fewer visible signalling tones.
        stable = fft.fftshift(stable - np.median(stable))
        if within_hz is not None:
            hz = (np.arange(n) - n // 2) * rate_hz / n
            stable[(hz < within_hz[0]) | (hz > within_hz[1])] = 0
        for tone in tones:
            index = 852 * repeats - tone
            score[index : index + n] += stable
        # Continual pilots have no data modulation. In a weak fragment
        # their correlations survive even when the TPS variance is high.
        pilot = abs(differential.sum(axis=0)) / (magnitude.sum(axis=0) + 1e-20)
        del magnitude
        pilot = fft.fftshift(pilot - np.median(pilot))
        if within_hz is not None:
            pilot[(hz < within_hz[0]) | (hz > within_hz[1])] = 0
        other = np.zeros_like(score)
        for k in range(repeats):
            for pos in _PILOTS + 1704 * k:
                index = 1704 * repeats - pos
                other[index : index + n] += pilot
        ranked = np.r_[np.argsort(other)[-32:][::-1], np.argsort(score)[-64:][::-1]]
        centres = ranked - n // 2 - 852 * repeats
    else:
        centres = round(offset_hz * n / rate_hz) + np.arange(-8, 9)
    # The pilot and TPS rankings can nominate the same centre.
    for centre in dict.fromkeys(centres):
        if within_hz is not None:
            # Only use tones belonging to this candidate, even on a crowded slice.
            low, high = within_hz
            if not low - bandwidth_mhz * 5e5 <= centre * rate_hz / n <= high + bandwidth_mhz * 5e5:
                continue
        bins = tones + centre
        if within_hz is not None:
            bins = bins[(bins * rate_hz / n >= within_hz[0]) & (bins * rate_hz / n <= within_hz[1])]
        bins = bins[abs(bins) < n // 2]
        if len(bins) < 5:
            continue
        if differential is None:
            values = spectrum[:, bins]
            z = (values[1:] * values[:-1].conj()).sum(axis=1)
        else:
            z = differential[:, bins].sum(axis=1)
        phase = np.angle(np.sum(z * z)) / 2
        decisions = (z * np.exp(-1j * phase)).real < 0
        for flip in (False, True):
            bits = "".join(np.where(decisions ^ flip, "1", "0"))
            if result := _blocks(bits, mode, guard):
                return result
    return None
