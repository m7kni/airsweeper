"""Invented TI CC1101 2-FSK packets with a long alternating wake-up preamble."""

from __future__ import annotations

import numpy as np

from airsweeper.synth.base import IQ, Generator, fm
from airsweeper.synth.srd import _cc_body


def make(
    rng: np.random.Generator,
    seconds: float,
    *,
    wake_ms: int = 360,
    sync: int = 0xE9CAE9CA,
    deviation: float = 19_043,
) -> IQ:
    """Use the AskSin++ CC1101 radio settings with random packet contents."""
    rate = 240_000
    baud = 26_000_000 * 403 / 2**20
    out = np.zeros(round(seconds * rate), dtype=np.complex64)
    preamble = [0xAA] * round(wake_ms * baud / 8000)
    packet = preamble + list(sync.to_bytes(4)) + _cc_body(rng, False, 15)
    bits = np.unpackbits(np.array(packet, dtype=np.uint8))
    indices = np.arange(0, len(bits), baud / rate).astype(int)
    wave = fm(np.where(bits[indices], deviation, -deviation), rate)
    start = rate // 10
    out[start : start + len(wave)] = wave[: max(0, len(out) - start)]
    return out


GENERATORS = (Generator("homematic", 240_000, 55_000, (868_300_000, 868_300_000), make),)
