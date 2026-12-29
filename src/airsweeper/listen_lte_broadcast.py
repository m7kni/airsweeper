"""Read public LTE metadata from a generated, aligned FDD subframe zero.

3GPP TS 36.211 sections 6.6, 6.11 and 7.2 (PBCH, sync and sequences),
TS 36.212 sections 5.1 and 5.3.1 (coding and BCH), TS 36.331 Release 8
MasterInformationBlock and TS 36.101 table 5.6-1 (channel bandwidth).
The MIB does not carry PLMN, tracking area or cell identity. No SIBs are read.
"""

from binascii import crc_hqx
from functools import cache

import numpy as np
from numpy.typing import NDArray

from airsweeper.detectors.cellular import _lte_primary


def _sequence(*taps: int) -> NDArray[np.int8]:
    bits = [0, 0, 0, 0, 1]
    for i in range(26):
        bits.append(sum(bits[i + tap] for tap in taps) % 2)
    return 1 - 2 * np.array(bits, np.int8)


@cache
def _secondary(sector: int) -> NDArray[np.int8]:
    """Subframe zero sequences for all 168 groups, TS 36.211 section 6.11.2."""
    group = np.arange(168)[:, None]
    first = group // 30
    q = (group + first * (first + 1) // 2) // 30
    prime = group + q * (q + 1) // 2
    m0 = prime % 31
    m1 = (m0 + prime // 31 + 1) % 31
    n = np.arange(31)
    s, c, z = _sequence(0, 2), _sequence(0, 3), _sequence(0, 1, 2, 4)
    even = s[(n + m0) % 31] * c[(n + sector) % 31]
    odd = s[(n + m1) % 31] * c[(n + sector + 3) % 31] * z[(n + m0 % 8) % 31]
    return np.stack([even, odd], axis=2).reshape(168, 62)


def _scrambling(pci: int) -> NDArray[np.uint8]:
    # The two length-31 sequences start 1600 bits before the first PBCH bit.
    x, y = 1, pci
    bits = np.empty(2080, np.uint8)
    for i in range(bits.size):
        bits[i] = (x ^ y) & 1
        x = (x >> 1) | (((x & 9).bit_count() % 2) << 30)
        y = (y >> 1) | (((y & 15).bit_count() % 2) << 30)
    return bits[1600:]


def _block(bits: NDArray[np.uint8]) -> bytes | None:
    # A quarter of a normal-prefix PBCH carries four complete copies. Require
    # agreement, not a vote. Undo the convolutional sub-block permutation.
    if not np.all(bits.reshape(4, 120) == bits[:120]):
        return None
    order = []
    for column in range(32):
        permuted = int(f"{column:05b}"[::-1], 2) ^ 1
        if permuted >= 24:
            order.append(permuted - 24)
        order.append(permuted + 8)
    streams = np.empty((3, 40), np.uint8)
    streams[:, order] = bits[:120].reshape(3, 40)
    # Each possible starting register and stream zero determine one input.
    # The other two streams must match at every step and the register must close.
    triples = streams.T.tolist()
    for start in range(64):
        state = start
        word = 0
        for a, b, c in triples:
            bit = a ^ ((state & 0o33).bit_count() % 2)
            register = state | (bit << 6)
            if (register & 0o171).bit_count() % 2 != b or (register & 0o165).bit_count() % 2 != c:
                break
            state = register >> 1
            word = (word << 1) | bit
        else:
            if state == start:
                return word.to_bytes(5, "big")
    return None


def read_lte_broadcast(
    iq: NDArray[np.complex64], *, public_fields: bool = False
) -> dict[str, int] | None:
    """Check one generated 1 ms subframe at 1.92 MS/s, normal prefix, one port.

    Input starts at the first frame of the 40 ms BCH period. Return the
    physical cell ID and optionally nominal bandwidth, never a sync-only result.
    """
    if iq.shape != (1920,) or not np.isfinite(iq).all():
        return None
    # Each slot has a ten-sample initial prefix and six nine-sample prefixes.
    starts = np.array([10 + 5 * 137, 10 + 6 * 137, 970, 1107, 1244, 1381])
    grid = np.fft.fft(iq[starts[:, None] + np.arange(128)].astype(np.complex128))
    primary = grid[1, np.arange(-31, 32)]
    matches = np.conj(_lte_primary()) @ primary
    sector = int(np.argmax(abs(matches)))
    gain = matches[sector] / 62
    if not gain or abs(gain) ** 2 * 62 < 0.9 * np.vdot(primary, primary).real:
        return None
    secondary = grid[0, np.r_[-31:0, 1:32]] / gain
    errors = np.mean(abs(_secondary(sector) - secondary) ** 2, axis=1)
    group = int(np.argmin(errors))
    if errors[group] > 0.1:
        return None
    pci = group * 3 + sector
    carriers = np.r_[-36:0, 1:37]
    data = carriers[np.arange(72) % 3 != pci % 3]
    symbols = np.concatenate([grid[2:4, data].ravel(), grid[4:, carriers].ravel()]) / gain
    pairs = np.column_stack((symbols.real, symbols.imag))
    if np.any(abs(pairs) < 0.25):
        return None
    block = _block((pairs.ravel() < 0).astype(np.uint8) ^ _scrambling(pci))
    if block is None or crc_hqx(block, 0) != 0:
        return None
    # Reject reserved bandwidth codes and non-zero Release 8 spare bits.
    widths = (1_400_000, 3_000_000, 5_000_000, 10_000_000, 15_000_000, 20_000_000)
    index = block[0] >> 5
    if index >= len(widths) or int.from_bytes(block[:3]) & 0x3FF:
        return None
    result = {"pci": pci}
    if public_fields:
        result["bandwidth_hz"] = widths[index]
    return result
