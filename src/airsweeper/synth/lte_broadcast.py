"""Invented LTE FDD subframe zero, normal prefix, one antenna, central six blocks.

3GPP TS 36.211 sections 6.6, 6.11 and 7.2; TS 36.212 sections 5.1 and 5.3.1;
TS 36.331 Release 8 MasterInformationBlock. Only sync and PBCH are populated.
"""

import numpy as np

from airsweeper.synth.base import IQ, Bits, bits_of, crc
from airsweeper.synth.cellular import _gold, _lte_primary, _lte_secondary, _modulate, _qpsk


def _encode(block: Bits) -> Bits:
    # Tail biting: the last six bits precede the first. The leftmost generator
    # coefficient applies to the current input (TS 36.212 figure 5.1.3-1).
    streams = np.zeros((3, 40), np.uint8)
    for stream, polynomial in zip(streams, (0o133, 0o171, 0o165), strict=True):
        for delay in range(7):
            if polynomial & (64 >> delay):
                stream ^= np.roll(block, delay)
    # Table 5.1.4-2. Read down columns, dropping the 24 leading nulls per stream.
    columns = [
        1,
        17,
        9,
        25,
        5,
        21,
        13,
        29,
        3,
        19,
        11,
        27,
        7,
        23,
        15,
        31,
        0,
        16,
        8,
        24,
        4,
        20,
        12,
        28,
        2,
        18,
        10,
        26,
        6,
        22,
        14,
        30,
    ]
    padded = np.pad(streams, ((0, 0), (24, 0)), constant_values=2)
    ordered = padded.reshape(3, 2, 32)[:, :, columns].transpose(0, 2, 1).ravel()
    return np.tile(ordered[ordered != 2], 4)


def lte_broadcast(pci: int, bandwidth_index: int, *, bad_crc: bool = False) -> IQ:
    """Make 1 ms at 1.92 MS/s. Indices 6 and 7 exercise reserved bandwidth codes."""
    if not 0 <= pci < 504 or not 0 <= bandwidth_index < 8:
        raise ValueError("Expected a physical cell ID and a three-bit bandwidth index")
    group, sector = divmod(pci, 3)
    grid = np.zeros((2, 7, 72), np.complex64)
    grid[0, 5, 5:67] = _lte_secondary(group, sector, False)
    grid[0, 6, 5:67] = _lte_primary(sector)
    # Normal PHICH duration, resource one, invented SFN upper bits and ten spares.
    mib = bits_of((bandwidth_index << 21) | (2 << 18) | (37 << 10), 24)
    parity = crc(mib, 0x1021, 16) ^ int(bad_crc)
    coded = _encode(np.concatenate([mib, bits_of(parity, 16)]))
    symbols = _qpsk(coded ^ _gold(pci, 480).astype(np.uint8))
    # Reserve the reference positions of all four ports, even with one antenna.
    used = np.ones((4, 72), bool)
    used[:2, pci % 3 :: 3] = False
    grid[1, :4][used] = symbols
    return _modulate(grid, np.r_[-36:0, 1:37], 128, 128).astype(np.complex64)
