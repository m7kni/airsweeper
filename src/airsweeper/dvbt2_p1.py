"""DVB-T2 P1 signalling, ETSI EN 302 755 V1.4.1, clause 9.8, tables 68 to 70.

Only the two T2-base SISO patterns for 16K and 32K used by the synthetic
transmitter are recognised here. No inference from prefix length alone.
"""

from functools import cache

import numpy as np
from numpy.typing import NDArray
from scipy import fft

# Table 68, one bit per position from 42 to 809, most significant first.
_ACTIVE = bytes.fromhex(
    "34484b884bb78b884bb7b4778bb78b8874484b884bb78b884bb7b4778bb78b88"
    "74484b884bb78b8874484b8874487477b4484b884bb78b884bb7b4778bb78b88"
    "4bb7b477b44874778bb7b4778bb78b886122dee2dedd1ee2e122dee2e122e11d"
)
_BINS = np.flatnonzero(np.unpackbits(np.frombuffer(_ACTIVE, np.uint8))) + 42 - 426
_S1 = "124721741D482E7B"  # 000
_S2 = {
    "1000": "12E247B721D174841DED48B82EDE7B8B121D4748212E747B1D1248472E217B74",
    "1110": "2EDE7B8B1DED48B821D1748412E247B72E217B741D124847212E747B121D4748",
}


@cache
def _pattern(s2: str) -> NDArray[np.float32]:
    word = bytes.fromhex(_S1 + _S2[s2] + _S1)
    bits = np.unpackbits(np.frombuffer(word, np.uint8))
    state = 0b100111001000110
    signs = np.empty(384, np.float32)
    phase = 0
    for i, bit in enumerate(bits.tolist()):
        phase ^= bit
        feedback = (state ^ (state >> 1)) & 1
        state = (state >> 1) | (feedback << 14)
        signs[i] = 1 - 2 * (phase ^ feedback)
    return signs


def read(iq: NDArray[np.complex64], mode: str) -> str | None:
    """Read S2 if both copies of S1 also agree. P1 starts near sample 512 at rate 1/T."""
    if mode not in ("16k", "32k") or iq.size != 4096:
        return None
    s2 = "1000" if mode == "16k" else "1110"
    signs = _pattern(s2)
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
            return None
    return s2
