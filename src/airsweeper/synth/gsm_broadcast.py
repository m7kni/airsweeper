"""Invented GSM synchronisation burst (3GPP TS 45.002/003/004 and 44.018)."""

import numpy as np

from airsweeper.synth.base import IQ, Bits, bits_of, crc
from airsweeper.synth.cellular import _SYNC, _TRAINING, _gmsk, _normal


def _encode(info: Bits, polynomial: int, width: int, bad_check: bool) -> Bits:
    # Keep the convolutional code intact even for deliberately wrong parity.
    parity = bits_of(crc(info, polynomial, width), width) ^ 1
    parity[0] ^= int(bad_check)
    inputs = np.concatenate((info, parity))
    a = np.convolve(inputs, [1, 0, 0, 1, 1]) % 2
    b = np.convolve(inputs, [1, 1, 0, 1, 1]) % 2
    return np.column_stack((a, b)).ravel().astype(np.uint8)


def gsm_broadcast(frame: int, *, bad_check: bool = False, bsic: int = 37) -> IQ:
    """Make one centred SCH burst at four samples per bit, without guard time."""
    if not 0 <= frame < 2048 * 1326 or frame % 51 not in (1, 11, 21, 31, 41):
        raise ValueError("Expected an SCH frame number")
    t1, t2, t3p = frame // 1326, frame % 26, (frame % 51 - 1) // 10
    fields = np.concatenate((bits_of(bsic, 6), bits_of(t1, 11), bits_of(t2, 5), bits_of(t3p, 3)))
    fields[:24] = fields[:24].reshape(3, 8)[:, ::-1].ravel()
    sync = _encode(fields, 0x175, 10, bad_check)
    tail = np.zeros(3, np.uint8)
    return _gmsk(np.concatenate((tail, sync[:39], _SYNC, sync[39:], tail)))


def gsm_si_block(
    block: bytes,
    *,
    frame: int,
    bsic: int = 37,
    bad_sch: bool = False,
    bad_bcch: bool = False,
) -> IQ:
    """Five slot-zero bursts carrying one 23-octet BCCH block at four samples per bit."""
    if len(block) != 23:
        raise ValueError("expected a 23-octet BCCH block")
    bursts = [gsm_broadcast(frame, bad_check=bad_sch, bsic=bsic)]
    info = np.unpackbits(np.frombuffer(block, np.uint8), bitorder="little")
    fire = (1 << 26) | (1 << 23) | (1 << 17) | (1 << 3) | 1
    coded = _encode(info, fire, 40, bad_bcch)
    flags = np.ones(2, np.uint8)
    for row in range(4):
        data = np.empty(114, np.uint8)
        for i, bit in enumerate(coded[row::4]):
            data[2 * ((49 * (4 * i + row)) % 57) + i % 2] = bit
        payload = np.concatenate((data[:57], flags, data[57:]))
        bursts.append(_gmsk(_normal(payload, _TRAINING[bsic % 8])))
    iq = np.zeros((5, 5000), np.complex64)
    for row, burst in zip(iq, bursts, strict=True):
        row[:592] = burst
    return iq.ravel()[:20592]


def gsm_si3(
    *,
    frame: int = 103,
    bsic: int = 37,
    lai: bytes = b"\x00\xf1\x10\x12\x34",
    cell_id: int = 17,
    message_type: int = 0x1B,
    bad_sch: bool = False,
    bad_bcch: bool = False,
) -> IQ:
    """Five slot-zero bursts at four samples per bit, silent between bursts."""
    block = bytes((0x49, 6, message_type)) + cell_id.to_bytes(2, "big") + lai
    block += bytes.fromhex("00 00 00 00 00 00 00 00 00 2b 2b 2b 2b")
    return gsm_si_block(block, frame=frame, bsic=bsic, bad_sch=bad_sch, bad_bcch=bad_bcch)
