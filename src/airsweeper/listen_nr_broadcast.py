"""Check one aligned NR SS/PBCH block, not a carrier or a recording.

3GPP TS 38.211 sections 5.2.1, 7.3.3 and 7.4.1 to 7.4.3; TS 38.212 sections
5.1, 5.3.1, 5.4.1 and 7.1. Only case A, first block of the first half-frame.
Require a clean codeword rather than attempting error correction. The CRC covers
the scrambled BCH payload. Neither the carrier bandwidth nor the public network
and cell identifiers in SIB1 can be inferred from this block (TS 38.331).
"""

import numpy as np
from numpy.typing import NDArray

from .detectors.cellular import _nr_primary

# TS 38.212 polar coding tables: the 56 most reliable positions for N=512,
# the input permutation shortened by 108 and the rate matching sub-block order.
# fmt: off
INFORMATION = np.array([
    247, 253, 254, 255, 367, 375, 379, 381, 382, 383, 415, 431, 439, 442,
    443, 444, 445, 446, 447, 463, 469, 470, 471, 473, 474, 475, 476, 477,
    478, 479, 483, 485, 486, 487, 489, 490, 491, 492, 493, 494, 495, 497,
    498, 499, 500, 501, 502, 503, 504, 505, 506, 507, 508, 509, 510, 511,
])
INPUT = np.array([
    0, 2, 3, 5, 7, 10, 11, 12, 14, 15, 18, 19, 21, 24, 26, 30, 31, 32,
    1, 4, 6, 8, 13, 16, 20, 22, 25, 27, 33, 9, 17, 23, 28, 34, 29, *range(35, 56),
])
SUBBLOCK = np.array([
    0, 1, 2, 4, 3, 5, 6, 7, 8, 16, 9, 17, 10, 18, 11, 19,
    12, 20, 13, 21, 14, 22, 15, 23, 24, 25, 26, 28, 27, 29, 30, 31,
])
# fmt: on


def _gold(seed: int, length: int) -> NDArray[np.int8]:
    a, b = 1, seed
    bits = []
    for i in range(1600 + length):
        if i >= 1600:
            bits.append((a ^ b) & 1)
        a = (a >> 1) | (((a ^ (a >> 3)) & 1) << 30)
        b = (b >> 1) | (((b & 15).bit_count() & 1) << 30)
    return np.array(bits, dtype=np.int8)


def _matches(values: NDArray, reference: NDArray) -> bool:
    # Coherent match over one flat channel. Exclude silence explicitly.
    power = np.vdot(values, values).real
    return bool(power > 0 and abs(np.vdot(reference, values)) ** 2 > 0.9 * power * values.size)


def _pci(grid: NDArray) -> int | None:
    primary = grid[0, 56:183]
    secondary = grid[2, 56:183]
    for sector, reference in enumerate(_nr_primary()):
        if not _matches(primary, reference):
            continue
        x = [1, 0, 0, 0, 0, 0, 0]
        y = x.copy()
        for _ in range(120):
            x.append(x[-7] ^ x[-3])
            y.append(y[-7] ^ y[-6])
        first, second = 1 - 2 * np.array(x), 1 - 2 * np.array(y)
        for group in range(336):
            m = 15 * (group // 112) + 5 * sector
            if _matches(secondary, np.roll(first, -m) * np.roll(second, -(group % 112))):
                return 3 * group + sector
    return None


def _checked(bits: NDArray) -> bool:
    # Rate matching repeats the first 352 bits. Undo the sub-block shuffle,
    # then invert the polar transform (its own inverse over binary values).
    if not np.array_equal(bits[:352], bits[512:]):
        return False
    word = np.empty(512, dtype=np.int8)
    word.reshape(32, 16)[SUBBLOCK] = bits[:512].reshape(32, 16)
    for stage in range(9):
        half = 1 << stage
        pairs = word.reshape(-1, 2 * half)
        pairs[:, :half] ^= pairs[:, half:]
    if np.any(np.delete(word, INFORMATION)):
        return False
    block = np.empty(56, dtype=np.int8)
    block[INPUT] = word[INFORMATION]
    remainder = 0
    for bit in block:
        remainder = (remainder << 1) | int(bit)
        if remainder & (1 << 24):
            remainder ^= 0x1B2B117  # CRC24C
    return remainder == 0


def read_nr_broadcast(
    iq: NDArray[np.complex64], *, public_fields: bool = False
) -> dict[str, int | str] | None:
    """Check a centred block at 7.68 MS/s and optionally a scheduled SIB1."""
    size = 4 * 548
    if iq.ndim != 1 or not size <= iq.size <= (13164 if public_fields else size):
        return None
    if not np.isfinite(iq[:size]).all():
        return None
    symbols = iq[:size].reshape(4, 548)[:, 36:]
    grid = np.fft.fft(symbols.astype(np.complex128), axis=1)[:, np.arange(-120, 120)]
    pci = _pci(grid)
    if pci is None:
        return None
    carriers = np.arange(240)
    occupied = np.ones((3, 240), dtype=bool)
    occupied[1, 48:192] = False
    pilots = carriers % 4 == pci % 4
    received = grid[1:][occupied & pilots]
    seed = 2048 * (pci // 4 + 1) + 64 + pci % 4
    signs = 1 - 2 * _gold(seed, 288)
    reference = (signs[::2] + 1j * signs[1::2]) / np.sqrt(2)
    if not _matches(received, reference):
        return None
    gain = np.vdot(reference, received) / received.size
    data = grid[1:][occupied & ~pilots] / gain
    bits = (np.column_stack((data.real, data.imag)).ravel() < 0).astype(np.int8)
    if not _checked(bits ^ _gold(pci, 864)):
        return None
    result: dict[str, int | str] = {"pci": pci}
    if public_fields and iq.size == 13164:
        result.update(_sib1(iq, pci) or {})
    return result


def _sib1(iq: NDArray[np.complex64], pci: int) -> dict[str, int | str] | None:
    """Fixed allocation only, not a search for control messages.

    TS 38.211 §§5.2, 5.3, 7.3.1 and 7.4.1 (PDSCH DM-RS), normal prefix, 15 kHz.
    Slot 1, symbols 2 to 11, 12 centred PRBs starting four blocks into
    the SSB span. Port 0, DM-RS type 1, position 2, two CDM groups.
    """
    from .nr_sib1 import fields, transport

    if not np.isfinite(iq[7680:]).all():
        return None
    # The input starts at symbol 2 of slot 0. Symbol 7 has four extra prefix samples.
    symbols = np.arange(2, 12)
    starts = 7680 + (symbols - 2) * 548 + 36 + 4 * (symbols >= 7)
    grid = np.fft.fft(iq[starts[:, None] + np.arange(512)].astype(np.complex128))
    grid = grid[:, np.arange(-72, 72)]
    pilots = np.isin(symbols, [2, 6, 9])
    reference = []
    for symbol in symbols[pilots]:
        seed = (131072 * (15 + int(symbol)) * (2 * pci + 1) + 2 * pci) % 2**31
        signs = 1 - 2 * _gold(seed, 192)[48:]
        reference.extend((signs[::2] + 1j * signs[1::2]) / np.sqrt(2))
    known = np.asarray(reference)
    received = grid[pilots, ::2].ravel()
    if not _matches(received, known):
        return None
    gain = np.vdot(known, received) / known.size
    data = grid[~pilots].ravel() / gain
    pairs = np.column_stack((data.real, data.imag))
    if np.any(abs(pairs) < 0.25):
        return None
    bits = (pairs.ravel() < 0).astype(np.int8)
    payload = transport(bits ^ _gold((0xFFFF << 15) + pci, bits.size))
    return fields(payload) if payload is not None else None
