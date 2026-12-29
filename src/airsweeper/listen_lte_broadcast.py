"""Read public LTE metadata from a generated, aligned FDD subframe zero.

3GPP TS 36.211 sections 6.6, 6.11 and 7.2 (PBCH, sync and sequences),
TS 36.212 sections 5.1 and 5.3.1 (coding and BCH), TS 36.331 Release 8
MasterInformationBlock and TS 36.101 table 5.6-1 (channel bandwidth).
Only a separately checked SIB1 can supply PLMN, tracking area or cell identity.
The fixed SIB1 profile follows TS 36.211 sections 6.3, 6.4 and 6.10, TS 36.212
sections 5.1 and 5.3.2, TS 36.213 section 7.1.7 and TS 36.331 sections 5.2 and 6.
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
def _secondary(sector: int, *, later: bool = False) -> NDArray[np.int8]:
    """Sync sequences for all 168 groups, TS 36.211 section 6.11.2."""
    group = np.arange(168)[:, None]
    first = group // 30
    q = (group + first * (first + 1) // 2) // 30
    prime = group + q * (q + 1) // 2
    m0 = prime % 31
    m1 = (m0 + prime // 31 + 1) % 31
    if later:
        m0, m1 = m1, m0
    n = np.arange(31)
    s, c, z = _sequence(0, 2), _sequence(0, 3), _sequence(0, 1, 2, 4)
    even = s[(n + m0) % 31] * c[(n + sector) % 31]
    odd = s[(n + m1) % 31] * c[(n + sector + 3) % 31] * z[(n + m0 % 8) % 31]
    return np.stack([even, odd], axis=2).reshape(168, 62)


def _scrambling(seed: int, count: int = 480) -> NDArray[np.uint8]:
    # The two length-31 sequences start 1600 bits before the first bit.
    x, y = 1, seed
    bits = np.empty(1600 + count, np.uint8)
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
) -> dict[str, int | str] | None:
    """Check generated FDD samples at 1.92 MS/s, normal prefix, one port.

    Supply 1 ms starting a 40 ms BCH period for PCI. With public_fields,
    accept up to 6 ms, include nominal bandwidth and try scheduled SIB1
    only on a complete sixth subframe. Keep checked MIB fields on failure.
    """
    if iq.ndim != 1 or not 1920 <= iq.size <= (11520 if public_fields else 1920):
        return None
    if not np.isfinite(iq[:1920]).all():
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
    result: dict[str, int | str] = {"pci": pci}
    if public_fields:
        result["bandwidth_hz"] = widths[index]
        # At the start of the BCH period, SFN mod 8 is either 0 or 4.
        if iq.size == 11520 and index == 0 and not block[1] & 4:
            fields = _sib1(iq, pci)
            if fields is not None:
                result.update(fields)
    return result


@cache
def _rate_map() -> NDArray[np.int64]:
    """Map the fixed RV 0 allocation back to three streams of K+4 bits."""
    # TS 36.212 section 5.1.4, turbo codes: six rows of 32, 20 leading nulls.
    columns = [int(f"{i:05b}"[::-1], 2) for i in range(32)]
    order = np.repeat(columns, 6) + np.tile(np.arange(6) * 32, 32)
    circular = np.empty(576, np.int64)
    circular[:192] = order - 20
    circular[192::2] = np.where(order < 20, -1, 172 + order - 20)
    third = (order + 1) % 192
    circular[193::2] = np.where(third < 20, -1, 344 + third - 20)
    sequence = np.r_[circular[12:], circular[:12]]
    return np.resize(sequence[sequence >= 0], 1224)


def _parity(data: list[int], parity: list[int], tail: list[int]) -> bool:
    # Constituent polynomials 1+D²+D³ and 1+D+D³, including termination.
    state = 0
    for bit, check in zip(data + tail[::2], parity + tail[1::2], strict=True):
        feedback = bit ^ ((state & 6).bit_count() & 1)
        if check != feedback ^ ((state & 5).bit_count() & 1):
            return False
        state = ((state << 1) | feedback) & 7
    return state == 0


def _transport(bits: NDArray[np.uint8]) -> str | None:
    # Require every repetition to agree and both turbo codes to pass exactly.
    indices = _rate_map()
    word = np.empty(516, np.uint8)
    word[indices] = bits
    if not np.array_equal(word[indices], bits):
        return None
    streams = word.reshape(3, 172)
    data, first, second = streams[:, :168].tolist()
    tail = streams[:, 168:].T.ravel().tolist()
    # TS 36.212 table 5.1.3-3, K = 168, f1 = 101, f2 = 84.
    interleaved = [data[(101 * i + 84 * i * i) % 168] for i in range(168)]
    if not _parity(data, first, tail[:6]) or not _parity(interleaved, second, tail[6:]):
        return None
    # CRC24A across the entire transport block including the transmitted check.
    remainder = 0
    for bit in data:
        remainder = (remainder << 1) | bit
        if remainder & (1 << 24):
            remainder ^= 0x1864CFB
    return "".join(map(str, data[:144])) if remainder == 0 else None


def _sib1_fields(bits: str) -> dict[str, int | str] | None:
    # Release 8 unaligned PER, c1/SIB1, no optionals except the mandatory
    # first MCC, one PLMN, two MNC digits and notReserved. Reject other layouts.
    if bits[:10] != "0100000001" or bits[22] != "0" or bits[31] != "1":
        return None
    digits = [int(bits[i : i + 4], 2) for i in (10, 14, 18, 23, 27)]
    if max(digits) > 9:
        return None
    # notBarred, allowed, no CSG, no offset, q-RxLevMin -62, band 3.
    # One rf8 entry, empty mapping, ms1 window, tag zero and zero padding.
    if bits[76:80] != "1000" or int(bits[80:86], 2) != 8 or int(bits[86:92], 2) != 2:
        return None
    if "1" in bits[92:]:
        return None
    return {
        "plmn": "".join(map(str, digits)),
        "tac": int(bits[32:48], 2),
        "cell_id": int(bits[48:76], 2),
    }


def _sib1(iq: NDArray[np.complex64], pci: int) -> dict[str, int | str] | None:
    """Check the first six ms of an invented 1.4 MHz FDD frame at 1.92 MS/s.

    Known schedule only, not a control-channel reader: SFN mod 8 = 0, subframe
    five, normal prefix, one port, CFI 2, all six blocks, SI-RNTI format 1A,
    TBS index 5 with the two-block table column (144 bits), QPSK and RV 0.
    """
    if not np.isfinite(iq[9600:]).all():
        return None
    starts = 9600 + 10 + np.arange(14) * 137 + np.arange(14) // 7
    grid = np.fft.fft(iq[starts[:, None] + np.arange(128)].astype(np.complex128))[
        :, np.r_[-36:0, 1:37]
    ]
    primary = np.delete(_lte_primary()[pci % 3], 31)
    gain = np.vdot(primary, grid[6, 5:67]) / 62
    if not gain or np.mean(abs(grid[6, 5:67] / gain - primary) ** 2) > 0.1:
        return None
    secondary = _secondary(pci % 3, later=True)[pci // 3]
    if np.mean(abs(grid[5, 5:67] / gain - secondary) ** 2) > 0.1:
        return None
    # Three control symbols, two sync symbols and port-zero reference cells excluded.
    cells = []
    for symbol in (3, 4, 7, 8, 9, 10, 11, 12, 13):
        row = grid[symbol]
        if symbol in (4, 7, 11):
            shift = pci if symbol == 7 else pci + 3
            row = row[(np.arange(72) - shift) % 6 != 0]
        cells.append(row)
    values = np.concatenate(cells) / gain
    pairs = np.column_stack((values.real, values.imag))
    if np.any(abs(pairs) < 0.25):
        return None
    seed = (0xFFFF << 14) | (5 << 9) | pci
    block = _transport((pairs.ravel() < 0).astype(np.uint8) ^ _scrambling(seed, 1224))
    return _sib1_fields(block) if block is not None else None
