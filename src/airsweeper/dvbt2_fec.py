"""Hard-decision L1 signalling checks, ETSI EN 302 755 V1.4.1.

Verify the received shortened and punctured codewords. Do not estimate or
correct bad bits. These checks operate only on public signalling blocks.
"""

from functools import cache, lru_cache

import numpy as np
from numpy.typing import NDArray

# Table 7(b), exponents below x**14 of the factors of the short BCH generator.
_BCH_FACTORS = (
    (0, 1, 3, 5),
    (0, 6, 8, 11),
    (0, 1, 2, 6, 9, 10),
    (0, 4, 7, 8, 10, 12),
    (0, 2, 4, 6, 8, 9, 11, 13),
    (0, 3, 7, 8, 9, 13),
    (0, 2, 5, 6, 7, 10, 11, 13),
    (0, 5, 8, 9, 10, 11),
    (0, 1, 2, 3, 9, 10),
    (0, 3, 6, 9, 11, 12),
    (0, 4, 11, 12),
    (0, 1, 2, 3, 5, 6, 7, 8, 10, 13),
)


@cache
def _bch_generator() -> int:
    poly = 1
    for terms in _BCH_FACTORS:
        product = poly << 14
        for term in terms:
            product ^= poly << term
        poly = product
    return poly


def _remainder(bits: int, poly: int) -> int:
    while (shift := bits.bit_length() - poly.bit_length()) >= 0:
        bits ^= poly << shift
    return bits


def _crc(data: bytes) -> int:
    # Annex F CRC-32, MSB first, initial all ones, no final XOR.
    state = 0xFFFFFFFF
    for octet in data:
        state ^= octet << 24
        for _ in range(8):
            state = ((state << 1) & 0xFFFFFFFF) ^ (0x04C11DB7 if state >> 31 else 0)
    return state


@cache
def _unpunctured() -> NDArray[np.intp]:
    # Table 42: omit 31 full groups and the first 328 bits of group 23.
    # The other four groups are 1, 6, 15 and 30. Group = parity index mod 36.
    at = np.arange(12960)
    keep = np.isin(at % 36, [1, 6, 15, 30]) | ((at % 36 == 23) & (at // 36 >= 328))
    return at[keep]


def _ldpc_parity(bits: NDArray[np.uint8]) -> NDArray[np.uint8]:
    # Table 40 leaves the first 200 systematic bits in group 0 and the BCH
    # parity at positions 3072 to 3239 (group 8). Only those two rows of
    # Table B.1 can contribute; all other inputs are shortened zeros.
    parity = np.zeros(12960, np.uint8)
    for positions, addresses in (
        (
            np.flatnonzero(bits[:200]),
            [6295, 9626, 304, 7695, 4839, 4936, 1660, 144, 11203, 5567, 6347, 12557],
        ),
        (np.flatnonzero(bits[200:368]) + 192, [9840, 12726, 4977]),
    ):
        np.bitwise_xor.at(parity, (np.asarray(addresses) + positions[:, None] * 36) % 12960, 1)
    return np.bitwise_xor.accumulate(parity)[_unpunctured()]


def pre(bits: NDArray[np.uint8]) -> bytes | None:
    """Return the 168 information bits only if CRC, BCH and LDPC all agree."""
    if bits.size != 1840:
        return None
    data = np.packbits(bits[:368]).tobytes()
    if _crc(data[:25]):
        return None
    codeword = (int.from_bytes(data[:25], "big") << (2872 + 168)) | int.from_bytes(data[25:], "big")
    if _remainder(codeword, _bch_generator()):
        return None
    if not np.array_equal(_ldpc_parity(bits[:368]), bits[368:]):
        return None
    return data[:21]


# Table 41, the order of shortened information groups for L1-post.
_POST_SHORTEN = (
    (18, 17, 16, 15, 14, 13, 12, 11, 4, 10, 9, 8, 3, 2, 7, 6, 5, 1, 19, 0),
    (18, 17, 16, 15, 14, 13, 12, 11, 4, 10, 9, 8, 7, 3, 2, 1, 6, 5, 19, 0),
    (18, 17, 16, 4, 15, 14, 13, 12, 3, 11, 10, 9, 2, 8, 7, 1, 6, 5, 19, 0),
)
# Table 43, the order of punctured LDPC parity groups for L1-post.
_POST_PUNCTURE = (
    (6, 4, 18, 9, 13, 8, 15, 20, 5, 17, 2, 24, 10, 22, 12, 3, 16, 23, 1, 14, 0, 21, 19, 7, 11),
    (6, 4, 13, 9, 18, 8, 15, 20, 5, 17, 2, 22, 24, 7, 12, 1, 16, 23, 14, 0, 21, 10, 19, 11, 3),
    (6, 15, 13, 10, 3, 17, 21, 8, 5, 19, 2, 23, 16, 24, 7, 18, 1, 12, 20, 0, 4, 14, 9, 11, 22),
)
# Table B.2, rate 1/2 short LDPC parity accumulators.
_POST_LDPC = (
    (20, 712, 2386, 6354, 4061, 1062, 5045, 5158),
    (21, 2543, 5748, 4822, 2348, 3089, 6328, 5876),
    (22, 926, 5701, 269, 3693, 2438, 3190, 3507),
    (23, 2802, 4520, 3577, 5324, 1091, 4667, 4449),
    (24, 5140, 2003, 1263, 4742, 6497, 1185, 6202),
    (0, 4046, 6934),
    (1, 2855, 66),
    (2, 6694, 212),
    (3, 3439, 1158),
    (4, 3850, 4422),
    (5, 5924, 290),
    (6, 1467, 4049),
    (7, 7820, 2242),
    (8, 4606, 3080),
    (9, 4633, 7877),
    (10, 3884, 6868),
    (11, 8935, 4996),
    (12, 3028, 764),
    (13, 5988, 1057),
    (14, 7411, 3450),
)


def post_block(bits: NDArray[np.uint8], size: int, modulation: int) -> NDArray[np.uint8] | None:
    """Verify one LDPC block and undo its shortening (before descrambling)."""
    if not (0 < size <= 7032 and size + 168 <= bits.size <= size + 9168 and 0 <= modulation <= 3):
        return None
    config = max(0, modulation - 1)
    padded = np.zeros(7032, np.bool_)
    left = len(padded) - size
    for group in _POST_SHORTEN[config]:
        lo, hi = group * 360, min(len(padded), (group + 1) * 360)
        n = min(left, hi - lo)
        padded[hi - n : hi] = True
        left -= n
    info = np.zeros(7200, np.uint8)
    info[:7032][~padded] = bits[:size]
    info[7032:] = bits[size : size + 168]
    if _remainder(int.from_bytes(np.packbits(info).tobytes(), "big"), _bch_generator()):
        return None
    parity = np.zeros(9000, dtype=np.uint8)
    for group, addresses in zip(info.reshape(20, 360), _POST_LDPC, strict=True):
        shifts = np.flatnonzero(group)[:, None] * 25
        np.bitwise_xor.at(parity, (np.asarray(addresses) + shifts) % 9000, 1)
    parity = np.bitwise_xor.accumulate(parity)
    omit = len(parity) - (bits.size - size - 168)
    for group in _POST_PUNCTURE[config]:
        n = min(360, omit)
        parity[group : group + 25 * n : 25] = 255
        omit -= n
    if not np.array_equal(parity[parity != 255], bits[size + 168 :]):
        return None
    return bits[:size]


@lru_cache(maxsize=16)
def post_scramble(size: int) -> NDArray[np.uint8]:
    """The public L1-post channel randomizer in Figure 30, not payload protection."""
    state = 0b100101010000000
    sequence = np.empty(size, np.uint8)
    for i in range(size):
        bit = (state ^ (state >> 1)) & 1
        state = (state >> 1) | (bit << 14)
        sequence[i] = bit
    return sequence


def post_crc(bits: NDArray[np.uint8]) -> bool:
    """Check the Annex F CRC following a possibly non-octet-aligned message."""
    whole = bits.size // 8 * 8
    state = _crc(np.packbits(bits[:whole]).tobytes())
    for bit in bits[whole:].tolist():
        top = (state >> 31) ^ bit
        state = ((state << 1) & 0xFFFFFFFF) ^ (0x04C11DB7 if top else 0)
    return state == 0
