"""Invented LTE FDD broadcast, normal prefix, one antenna, central six blocks.

3GPP TS 36.211 sections 6.3, 6.4, 6.6, 6.10, 6.11 and 7.2; TS 36.212
sections 5.1, 5.3.1 and 5.3.2 (table 5.1.3-3 for K = 168); TS 36.213
section 7.1.7; TS 36.331 Release 8 MasterInformationBlock and SIB1.
Only sync, PBCH and (optionally) the scheduled SIB1 resources are populated.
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


def lte_broadcast(pci: int, bandwidth_index: int, *, bad_crc: bool = False, sfn: int = 148) -> IQ:
    """Make 1 ms at a BCH period start. Indices 6 and 7 exercise reserved width codes."""
    if not 0 <= sfn < 1024 or sfn % 4:
        raise ValueError("Expected a system frame number at the start of a BCH period")
    if not 0 <= pci < 504 or not 0 <= bandwidth_index < 8:
        raise ValueError("Expected a physical cell ID and a three-bit bandwidth index")
    group, sector = divmod(pci, 3)
    grid = np.zeros((2, 7, 72), np.complex64)
    grid[0, 5, 5:67] = _lte_secondary(group, sector, False)
    grid[0, 6, 5:67] = _lte_primary(sector)
    # Normal PHICH duration, resource one, invented SFN upper bits and ten spares.
    mib = bits_of((bandwidth_index << 21) | (2 << 18) | ((sfn // 4) << 10), 24)
    parity = crc(mib, 0x1021, 16) ^ int(bad_crc)
    coded = _encode(np.concatenate([mib, bits_of(parity, 16)]))
    symbols = _qpsk(coded ^ _gold(pci, 480).astype(np.uint8))
    # Reserve the reference positions of all four ports, even with one antenna.
    used = np.ones((4, 72), bool)
    used[:2, pci % 3 :: 3] = False
    grid[1, :4][used] = symbols
    return _modulate(grid, np.r_[-36:0, 1:37], 128, 128).astype(np.complex64)


def _constituent(bits: Bits) -> tuple[list[int], list[int]]:
    # TS 36.212 figure 5.1.3-2. The final three inputs empty the register.
    parity, tail = [], []
    a = b = c = 0
    for bit in bits.tolist():
        feedback = bit ^ b ^ c
        parity.append(feedback ^ a ^ c)
        a, b, c = feedback, a, b
    for _ in range(3):
        tail.extend((b ^ c, a ^ c))
        a, b, c = 0, a, b
    return parity, tail


def _turbo(bits: Bits) -> Bits:
    i = np.arange(168)
    first, end = _constituent(bits)
    second, other = _constituent(bits[(101 * i + 84 * i**2) % 168])
    data = np.column_stack((bits, first, second))
    streams = np.vstack((data, np.reshape(end + other, (4, 3)))).T
    # Turbo sub-block permutation, with the extra one-position shift on stream two.
    padded = np.pad(streams, ((0, 0), (20, 0)), constant_values=2)
    padded[2] = np.roll(padded[2], -1)
    columns = [int(f"{j:05b}"[::-1], 2) for j in range(32)]
    v = padded.reshape(3, 6, 32)[:, :, columns].transpose(0, 2, 1).reshape(3, 192)
    buffer = np.concatenate((v[0], v[1:].T.ravel()))
    rotated = np.roll(buffer, -12)  # redundancy version zero: start at twice the row count
    return np.resize(rotated[rotated != 2], 1224).astype(np.uint8)


def lte_sib1(pci: int, plmn: str, tac: int, cell_id: int, *, bad_crc: bool = False) -> IQ:
    """Make the first six ms of SFN 144, with an invented five-digit network code.

    The known allocation is six blocks, CFI 2, format 1A, QPSK, TBS 144, RV 0.
    No control channels or other scheduled data are generated.
    """
    if len(plmn) != 5 or not plmn.isascii() or not plmn.isdigit():
        raise ValueError("Expected three MCC digits and two MNC digits")
    if not 0 <= tac < 2**16 or not 0 <= cell_id < 2**28:
        raise ValueError("Expected a 16-bit tracking area and a 28-bit cell ID")
    iq = np.zeros(6 * 1920, np.complex64)
    iq[:1920] = lte_broadcast(pci, 0, sfn=144)
    # BCCH-DL-SCH-Message.c1.systemInformationBlockType1, unaligned PER.
    # No optionals, one PLMN with MCC, not reserved, no CSG, band 3,
    # one scheduling entry with only SIB2 implicit. Pad the transport block.
    digits = [f"{int(digit):04b}" for digit in plmn]
    header = "01" + "000" + "0" + "000" + "1"
    network = "".join(digits[:3]) + "0" + "".join(digits[3:]) + "1"
    access = f"{tac:016b}{cell_id:028b}" + "100"
    selection = "0" + "001000" + "000010"
    schedule = "00000" + "000" + "00000" + "000" + "00000"
    text = (header + network + access + selection + schedule).ljust(144, "0")
    message = np.array(list(text), np.uint8)
    check = crc(message, 0x864CFB, 24) ^ int(bad_crc)
    coded = _turbo(np.concatenate([message, bits_of(check, 24)]))
    sequence = _gold((65535 << 14) + (5 << 9) + pci, coded.size)
    grid = np.zeros((2, 7, 72), np.complex64)
    grid[0, 5, 5:67] = _lte_secondary(pci // 3, pci % 3, True)
    grid[0, 6, 5:67] = _lte_primary(pci % 3)
    used = np.ones_like(grid, bool)
    used[0, :3] = used[0, 5:] = False
    used[1, 0, pci % 6 :: 6] = False
    used[:, 4, (pci + 3) % 6 :: 6] = False
    grid[used] = _qpsk(coded ^ sequence.astype(np.uint8))
    iq[5 * 1920 :] = _modulate(grid, np.r_[-36:0, 1:37], 128, 128)
    return iq
