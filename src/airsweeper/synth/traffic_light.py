"""Invented light replies for offline reader tests."""

import numpy as np
from scipy import signal

from airsweeper.synth.base import fm, rrc_taps


def _block(values):
    even = [9, 3, 1, 11, 12, 6, 4, 14]
    odd = [5, 15, 13, 7, 0, 10, 8, 2]
    symbols = []
    previous = 0
    tribits = np.unpackbits(np.array(values, dtype=np.uint8)).reshape(-1, 3).tolist()
    for bits in [*tribits, [0, 0, 0]]:
        state = 4 * bits[0] + 2 * bits[1] + bits[2]
        alphabet = odd if previous in (2, 3, 4, 5) else even
        shift = (0, 2, 0, 2, 4, 6, 4, 6)[previous]
        pair = alphabet[(state + shift) % 8]
        symbols.append((2 * (pair // 4) - 3, 2 * (pair % 4) - 3))
        previous = state
    return np.vstack([symbols[i::4] for i in range(4)]).ravel()


def light(*, aspect=1, running=True, position=8, fault=None):
    """A single synthetic status burst sampled at 50 kHz."""
    status = [
        0x21,
        12,
        0xCA,
        0xFE,
        0xA0 if running else 0x90,
        position,
        255 if running else 0,
        aspect if running else 27,
        37,
        0,
        0,
        255,
        255,
    ]
    status.extend([sum(status[2:11]) % 256, 0xF5] + [0] * 9)
    if fault == "other":
        status[:2] = [0x73, 0x42]
    elif isinstance(fault, int):
        status[fault] ^= 1
    preamble = np.tile([3, 3, -3, -3], 24)
    sync = np.unpackbits(np.frombuffer(bytes.fromhex("223749f25b1b"), dtype=np.uint8))
    levels = np.array([-1, -3, 1, 3])[sync.reshape(-1, 2) @ [2, 1]]
    symbols = np.r_[
        np.zeros(18), preamble, levels, _block(status[:12]), _block(status[12:]), np.zeros(6)
    ]
    taps = rrc_taps(10, 0.2, span=12)
    shaped = np.convolve(np.repeat(symbols, 10), taps / taps.sum(), "same")
    wave = fm(450 + 1450 * shaped, 96000)
    return signal.resample_poly(wave, 25, 48)
