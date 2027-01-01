"""DVB-T2 P1, ETSI EN 302 755 V1.4.1 tables 18 to 20 and 68 to 69.

Read both S1 copies and S2. The extended carrier flag is not in P1: it is
BWT_EXT in L1-pre. Reserved and non-T2 patterns do not describe a T2 frame.
"""

from collections.abc import Iterator
from dataclasses import dataclass
from functools import cache

import numpy as np
from numpy.typing import NDArray
from scipy import fft, signal

# Table 68, one bit per position from 42 to 809, most significant first.
_ACTIVE = bytes.fromhex(
    "34484b884bb78b884bb7b4778bb78b8874484b884bb78b884bb7b4778bb78b88"
    "74484b884bb78b8874484b8874487477b4484b884bb78b884bb7b4778bb78b88"
    "4bb7b477b44874778bb7b4778bb78b886122dee2dedd1ee2e122dee2e122e11d"
)
_BINS = np.flatnonzero(np.unpackbits(np.frombuffer(_ACTIVE, np.uint8))) + 42 - 426
_S1 = (
    "124721741D482E7B",
    "47127421481D7B2E",
    "217412472E7B1D48",
    "742147127B2E481D",
    "1D482E7B12472174",
    "481D7B2E47127421",
    "2E7B1D4821741247",
    "7B2E481D74214712",
)
_S2 = (
    "121D4748212E747B1D1248472E217B7412E247B721D174841DED48B82EDE7B8B",
    "4748121D747B212E48471D127B742E2147B712E2748421D148B81DED7B8B2EDE",
    "212E747B121D47482E217B741D12484721D1748412E247B72EDE7B8B1DED48B8",
    "747B212E4748121D7B742E2148471D12748421D147B712E27B8B2EDE48B81DED",
    "1D1248472E217B74121D4748212E747B1DED48B82EDE7B8B12E247B721D17484",
    "48471D127B742E214748121D747B212E48B81DED7B8B2EDE47B712E2748421D1",
    "2E217B741D124847212E747B121D47482EDE7B8B1DED48B821D1748412E247B7",
    "7B742E2148471D12747B212E4748121D7B8B2EDE48B81DED748421D147B712E2",
    "12E247B721D174841DED48B82EDE7B8B121D4748212E747B1D1248472E217B74",
    "47B712E2748421D148B81DED7B8B2EDE4748121D747B212E48471D127B742E21",
    "21D1748412E247B72EDE7B8B1DED48B8212E747B121D47482E217B741D124847",
    "748421D147B712E27B8B2EDE48B81DED747B212E4748121D7B742E2148471D12",
    "1DED48B82EDE7B8B12E247B721D174841D1248472E217B74121D4748212E747B",
    "48B81DED7B8B2EDE47B712E2748421D148471D127B742E214748121D747B212E",
    "2EDE7B8B1DED48B821D1748412E247B72E217B741D124847212E747B121D4748",
    "7B8B2EDE48B81DED748421D147B712E27B742E2148471D12747B212E4748121D",
)
_BASE_FFT = (2048, 8192, 4096, 1024, 16384, 32768, 8192, 32768)
_LITE_FFT = (2048, 8192, 4096, 16384, 16384, 0, 8192, 0)


@dataclass(frozen=True, slots=True)
class P1:
    start: int
    offset_bins: float
    s1: int
    s2: int

    @property
    def fft(self) -> int | None:
        """FFT size for T2-Base or T2-Lite; None for a non-T2 or reserved pattern."""
        table = _LITE_FFT if self.s1 in (3, 4) else _BASE_FFT if self.s1 in (0, 1) else ()
        return (table[self.s2 >> 1] or None) if table else None

    @property
    def mixed(self) -> bool:
        return bool(self.s2 & 1)

    @property
    def miso(self) -> bool:
        return self.s1 in (1, 4)

    @property
    def lite(self) -> bool:
        return self.s1 in (3, 4)


def _scrambler() -> NDArray[np.float32]:
    state = 0b100111001000110
    signs = np.empty(384, np.float32)
    for i in range(len(signs)):
        feedback = (state ^ (state >> 1)) & 1
        state = (state >> 1) | (feedback << 14)
        signs[i] = 1 - 2 * feedback
    return signs


def _dbpsk(word: str) -> NDArray[np.float32]:
    bits = np.unpackbits(np.frombuffer(bytes.fromhex(word), np.uint8))
    return (1 - 2 * (np.cumsum(bits, dtype=np.int32) % 2)).astype(np.float32)


_SCRAMBLER = _scrambler()
_S1_SIGNS = np.stack([_dbpsk(word) for word in _S1])
_S2_SIGNS = np.stack([_dbpsk(word) for word in _S2])
_SHIFT = np.exp(2j * np.pi * np.arange(2048) / 1024)


@cache
def _pattern(value: int) -> NDArray[np.float32]:
    return _dbpsk(_S1[0] + _S2[value] + _S1[0]) * _SCRAMBLER


def _known(iq: NDArray[np.complex64], value: int) -> bool:
    signs = _pattern(value)
    # Allow a timing error in the C-A-B correlation and a centre error of
    # eight carriers. Half-carrier steps keep most of each tone in its bin.
    offsets = np.arange(-8, 8.5, 0.5)[:, None]
    turns = np.exp(-2j * np.pi * offsets * np.arange(iq.size) / 1024).astype(np.complex64)
    trial = turns * iq
    grid = np.zeros(1024, np.complex64)
    grid[_BINS] = signs
    reference = fft.fft(fft.ifft(grid), n=iq.size)
    matches = fft.ifft(fft.fft(trial, axis=1) * reference.conj(), axis=1)
    # A follows the 542 T shifted copy. Keep the search within 128 T.
    low = 512 + 542 - 128
    peaks = np.abs(matches[:, low : low + 257])
    row, at = np.unravel_index(peaks.argmax(), peaks.shape)
    start = low + int(at)
    received = fft.fft(trial[row, start : start + 1024])[_BINS] * signs
    # A good middle must not hide a missing or different S1 at either end.
    for part in (received, received[:64], received[64:320], received[320:]):
        power = float(np.mean(np.abs(part) ** 2))
        if not power > 0 or abs(part.mean()) ** 2 < 0.45 * power:
            return False
    return True


def _sum(x, n):
    run = np.concatenate(([0], np.cumsum(x, dtype=np.complex128)))
    return run[n:] - run[:-n]


def _pick(x, patterns) -> int | None:
    power = float(np.mean(np.abs(x) ** 2))
    scores = np.abs(patterns @ x / x.size) ** 2
    best = int(scores.argmax())
    return best if power > 0 and scores[best] >= 0.45 * power else None


def _decode(iq, start: int, offset: float) -> P1 | None:
    at = np.arange(1024)
    # Estimate fractional offset from C to A. The phase wraps every 1024/542
    # carriers, so try those aliases rather than quantising the tuned frequency.
    for alias in (0, -1, 1, -2, 2, -3, 3, -4, 4):
        bins = offset + alias * 1024 / 542
        main = iq[start + 542 : start + 1566] * np.exp(-2j * np.pi * bins / 1024 * at)
        cells = fft.fft(main)[_BINS] * _SCRAMBLER
        first = _pick(cells[:64], _S1_SIGNS)
        if first is None or _pick(cells[320:], _S1_SIGNS) != first:
            continue
        middle = _pick(cells[64:320], _S2_SIGNS)
        if middle is None:
            continue
        # With no timing error, the one continuous DBPSK pattern has a
        # common phase. Checking it also rejects independently rotated parts.
        pattern = _dbpsk(_S1[first] + _S2[middle] + _S1[first])
        if float(abs(np.mean(cells * pattern)) ** 2) >= 0.45 * float(np.mean(abs(cells) ** 2)):
            return P1(start, bins, first, middle)
    return None


def search(iq: NDArray[np.complex64]) -> Iterator[P1]:
    """Find complete C-A-B preambles in a bounded cut sampled at exactly 1/T."""
    count = iq.size - 2048 + 1
    if count <= 0:
        return
    shift = np.resize(_SHIFT, iq.size)
    product = iq[542:] * iq[:-542].conj() * shift[:-542]
    left = _sum(product, 542)[:count]
    product = iq[482:] * iq[:-482].conj() * shift[482:].conj()
    right = _sum(product, 482)[1084 : 1084 + count]
    energy = _sum(np.abs(iq) ** 2, 2048).real
    # With equal gain on all three sections the sum of the two dot products
    # is half the total energy. A carrier can correlate, but not match CSS.
    peak = (abs(left) + abs(right)) / np.maximum(energy, 1e-30)
    peaks, _ = signal.find_peaks(np.pad(peak, 1), height=0.32, distance=2048)
    for start in peaks[:32] - 1:
        if not min(abs(left[start]), abs(right[start])) > 0.1 * energy[start]:
            continue
        offset = float(np.angle(left[start] * shift[start].conj())) / (2 * np.pi) * (1024 / 542)
        if result := _decode(iq, int(start), offset):
            yield result


def read(iq: NDArray[np.complex64], mode: str) -> str | None:
    """Compatibility reader for T2-Base SISO only; the sweep labels S1 as 000."""
    if iq.size != 4096:
        return None
    value = {"16k": 8, "32k": 14}.get(mode)
    if value is not None and _known(iq, value):
        return f"{value:04b}"
    for p1 in search(iq):
        if p1.s1 == 0 and p1.fft is not None and f"{p1.fft // 1024}k" == mode:
            return f"{p1.s2:04b}"
    return None
