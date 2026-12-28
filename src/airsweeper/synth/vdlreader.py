"""Invented AVLC frames in one ICAO Doc 9776 VDL Mode 2 burst."""

import numpy as np

from airsweeper.synth import aviation as air
from airsweeper.synth.base import bits_of, shape

RATE = air.VDL_BAUD * air.VDL_SPS


def burst(*frames: bytes, bad_fcs=False, errors=0):
    """Frame bytes exclude flags and FCS. Errors flip distinct coded octets."""
    flag = air._lsb_first(b"\x7e")
    parts = [flag]
    for frame in frames:
        check = air._reflected_crc(frame, 0xFFFF, invert=True)
        if bad_fcs:
            check = bytes([check[0] ^ 1, check[1]])
        parts.extend([air._stuff(air._lsb_first(frame + check)), flag])
    stream = np.concatenate(parts)
    data = np.packbits(stream, bitorder="little").tobytes()
    rows = [data[i : i + 249] for i in range(0, len(data), 249)]
    parity = []
    for row in rows:
        count = sum(2 for minimum in (3, 31, 68) if len(row) >= minimum)
        parity.append(air.rs_parity(row.ljust(249, b"\0"), 6)[:count])
    coded = bytearray()
    for blocks in (rows, parity):
        for col in range(max(map(len, blocks))):
            coded.extend(block[col] for block in blocks if col < len(block))
    for i in range(errors):
        coded[i + 2] ^= 1
    header = np.concatenate([np.zeros(3, np.uint8), bits_of(stream.size, 17)[::-1]])
    check_bits = air._vdl_header_code() @ header % 2
    bits = air._scramble(np.concatenate([header, check_bits, air._lsb_first(bytes(coded))]))
    triples = np.pad(bits, (0, -bits.size % 3)).reshape(-1, 3) @ [4, 2, 1]
    turns = [0] * 5 + list(air.VDL_UNIQUE) + [air.VDL_TURN[int(t)] for t in triples]
    symbols = np.exp(1j * np.pi * np.cumsum(turns) / 4)
    samples = shape(np.pad(symbols, 12), air.VDL_SPS, air._raised_cosine(air.VDL_SPS, 0.6))
    return samples.astype(np.complex64)
