"""Invent one NR case A SS/PBCH block (3GPP TS 38.211 and TS 38.212 section 7.1)."""

import numpy as np

from .base import IQ, Bits, bits_of, crc
from .cellular import _gold, _nr_primary, _nr_secondary, _qpsk

# TS 38.212 polar coding and rate matching tables, kept separate
# from the reader so changing its interleavers cannot change the fixture.
# fmt: off
_ROWS = np.array([
    247, 253, 254, 255, 367, 375, 379, 381, 382, 383, 415, 431, 439,
    441, *range(443, 448), 463, 469, 470, 471, *range(473, 480), 483,
    485, 486, 487, *range(489, 496), *range(497, 512),
])
_ORDER = np.array([
    108, 110, 111, 113, 115, 118, 119, 120, 122, 123, 126, 127, 129, 132, 134, 138, 139, 140,
    109, 112, 114, 116, 121, 124, 128, 130, 133, 135, 141, 117, 125, 131, 136, 142, 137,
    *range(143, 164),
]) - 108
_SUBBLOCK = [0, 1, 2, 4, 3, 5, 6, 7, 8, 16, 9, 17, 10, 18, 11, 19,
             12, 20, 13, 21, 14, 22, 15, 23, 24, 25, 26, 28, 27, 29, 30, 31]
# fmt: on


def _pbch(pci: int, bad_crc: bool) -> Bits:
    # Frame zero, first half-frame, first SSB, all MIB fields zero. The
    # interleaved payload is still zero before scrambling. G(7), G(8) and
    # G(10) carry the two SFN selector bits and the half-frame bit unchanged.
    payload = np.zeros(32, dtype=np.uint8)
    payload[np.delete(np.arange(32), [6, 24, 0])] = _gold(pci, 29)
    check = crc(payload, 0xB2B117, 24) ^ int(bad_crc)
    block = np.concatenate((payload, bits_of(check, 24)))
    # Row i of the Kronecker product has ones at every subset of i.
    encoded = np.zeros(512, dtype=np.int8)
    columns = np.arange(512)
    for row in _ROWS[block[_ORDER] == 1]:
        encoded[(columns & row) == columns] ^= 1
    ordered = encoded.reshape(32, 16)[_SUBBLOCK].ravel()
    return (np.resize(ordered, 864) ^ _gold(pci, 864)).astype(np.uint8)


def nr_broadcast(pci: int, *, bad_crc: bool = False) -> IQ:
    """Make four aligned OFDM symbols at 7.68 MS/s, optionally encoding a wrong CRC."""
    if not 0 <= pci < 1008:
        raise ValueError("NR PCI outside 0 to 1007")
    group, sector = divmod(pci, 3)
    grid = np.zeros((4, 512), dtype=np.complex64)
    grid[0, 192:319] = _nr_primary(sector)
    grid[2, 192:319] = _nr_secondary(group, sector)
    seed = 2048 * (pci // 4 + 1) + 64 + pci % 4
    pilots = iter(_qpsk(_gold(seed, 288)))
    data = iter(_qpsk(_pbch(pci, bad_crc)))
    for symbol in (1, 2, 3):
        for k in range(240):
            if symbol == 2 and 48 <= k < 192:
                continue
            grid[symbol, k + 136] = next(pilots if k % 4 == pci % 4 else data)
    body = np.fft.ifft(np.fft.ifftshift(grid, axes=1), norm="ortho")
    return np.concatenate((body[:, -36:], body), axis=1).ravel().astype(np.complex64)
