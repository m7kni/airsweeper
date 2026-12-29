"""Invented GSM synchronisation burst (3GPP TS 45.002/003/004 and 44.018)."""

import numpy as np

from airsweeper.synth.base import IQ, bits_of, crc
from airsweeper.synth.cellular import _SYNC, _gmsk


def gsm_broadcast(frame: int, *, bad_check: bool = False) -> IQ:
    """Make one centred SCH burst at four samples per bit, without guard time."""
    if not 0 <= frame < 2048 * 1326 or frame % 51 not in (1, 11, 21, 31, 41):
        raise ValueError("Expected an SCH frame number")
    t1, t2, t3p = frame // 1326, frame % 26, (frame % 51 - 1) // 10
    fields = np.concatenate((bits_of(37, 6), bits_of(t1, 11), bits_of(t2, 5), bits_of(t3p, 3)))
    fields[:24] = fields[:24].reshape(3, 8)[:, ::-1].ravel()
    # Keep the convolutional code intact even for deliberately wrong parity.
    parity = bits_of(crc(fields, 0x175, 10), 10) ^ 1
    parity[0] ^= int(bad_check)
    inputs = np.concatenate((fields, parity))
    a = np.convolve(inputs, [1, 0, 0, 1, 1]) % 2
    b = np.convolve(inputs, [1, 1, 0, 1, 1]) % 2
    sync = np.column_stack((a, b)).ravel().astype(np.uint8)
    tail = np.zeros(3, np.uint8)
    return _gmsk(np.concatenate((tail, sync[:39], _SYNC, sync[39:], tail)))
