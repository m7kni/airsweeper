"""Read frame timing from one aligned, centred GSM synchronisation burst.

3GPP TS 45.002 (burst and frame numbering), 45.004 (differential GMSK),
45.003 (SCH channel coding) and 44.018 (synchronisation information).
Only exact codewords count. There is no acquisition or error correction.
"""

import numpy as np
from numpy.typing import NDArray

from airsweeper.detectors.cellular import SYNC


def _checked(coded: NDArray[np.uint8]) -> NDArray[np.uint8] | None:
    # XOR of the two convolutional outputs gives the preceding input.
    # Recover it directly, then require both branches and all four tail bits.
    a, b = coded[::2], coded[1::2]
    u = np.zeros(a.size + 4, np.uint8)
    u[4:-1] = a[1:] ^ b[1:]
    if a[0] != b[0] or u[-4:].any() or not np.array_equal(a, u[4:] ^ u[1:-3] ^ u[:-4]):
        return None
    # Divide the information and uncomplemented parity by the full polynomial.
    word = u[4:-4].copy()
    word[25:] ^= 1
    remainder = 0
    for bit in word:
        remainder = (remainder << 1) | int(bit)
        if remainder & (1 << 10):
            remainder ^= 0x575
    return word[:25] if remainder == 0 else None


def read_gsm_broadcast(iq: NDArray[np.complex64]) -> dict[str, int] | None:
    """Return only the SCH frame number at four samples per bit (13 MHz / 12)."""
    if iq.shape != (148 * 4,) or not np.isfinite(iq).all() or not iq.all():
        return None
    # Phase direction in the centre of each symbol says whether the bit
    # changed. The initial tail bit is zero, regardless of preceding phase.
    x = iq.astype(np.complex128)
    turns = (x[6::4] * x[4::4].conj()).imag
    if np.any(turns == 0):
        return None
    bits = np.zeros(148, np.uint8)
    bits[1:] = np.bitwise_xor.accumulate((turns < 0).astype(np.uint8))
    if (
        bits[:3].any()
        or bits[-3:].any()
        or not np.array_equal(bits[42:-42], [int(c) for c in SYNC])
    ):
        return None
    info = _checked(np.concatenate((bits[3:42], bits[-42:-3])))
    if info is None:
        return None
    # SCH fields span octets sent low bit first, then a single final bit.
    first, second, third, last = map(int, np.packbits(info, bitorder="little"))
    t1 = ((first & 3) << 9) | (second << 1) | (third >> 7)
    t2 = (third >> 2) & 31
    reduced = ((third & 3) << 1) | last
    if t2 >= 26 or reduced > 4:
        return None
    t3 = 10 * reduced + 1
    return {"frame_number": 1326 * t1 + 51 * ((t3 - t2) % 26) + t3}
