"""Invented SF5 frames with three times the usual sweep at the same chip clock.

Semtech AN1200.22 chirps and the explicit header of Xu et al. (2022).
"""

import numpy as np

from airsweeper.synth import lora
from airsweeper.synth.base import IQ, Generator

RATE = 750_000
SIZE = 192


def packet(payload: list[int], *, fault: str = "", ordinary: bool = False) -> IQ:
    """Render a frame, optionally changing just one check or one chirp."""
    symbols = lora.symbols(payload, 5, 125_000, 1)
    if fault == "header-check":
        fields = lora._header(len(payload), 1)
        fields[-1] ^= 1
        block = lora._interleave([lora._hamming(n, 4) for n in fields])
        symbols[:8] = [(lora._ungray(s) + 1) % 32 for s in block]
    elif fault == "crc":
        symbols[8:13] = lora.symbols([payload[0] ^ 1, *payload[1:]], 5, 125_000, 1)[8:13]
    elif fault in {"header-parity", "payload-parity", "damage"}:
        index = {"header-parity": 7, "payload-parity": 12, "damage": 8}[fault]
        symbols[index] = (symbols[index] + 1) % 32
    ramp = (np.arange(SIZE) + 0.5) / SIZE

    def up(shift: int):
        return (ramp + shift / 32) % 1 - 0.5

    down = -up(0)
    # The short-factor pair immediately before this profile's explicit header
    # is shifted by one chip. Ordinary SF5 uses two unshifted chirps.
    extra = up(0 if ordinary or fault == "unshifted" else 1)
    parts = [up(0)] * 8 + [up(8), up(16), down, down, down[: SIZE // 4], extra, extra]
    if fault == "sync":
        parts[8] = up(16)
    elif fault == "wrong-down":
        parts[11] = -up(8)
    parts.extend(up(s) for s in symbols)
    phase = np.cumsum(np.concatenate(parts)) * (125_000 if ordinary else 375_000) / RATE
    out = np.exp(2j * np.pi * phase).astype(np.complex64)
    if fault in {"first-down", "second-down"}:
        index = 10 if fault == "first-down" else 11
        out[index * SIZE : (index + 1) * SIZE] = 0
    return out


def transmissions(rng: np.random.Generator, seconds: float, *, together: bool = False) -> IQ:
    out = np.zeros(round(seconds * RATE), np.complex64)
    for start in range(RATE // 20, len(out), RATE // 4):
        body = rng.integers(0, 256, 57 if together else int(rng.choice([16, 57]))).tolist()
        frame = packet(body)
        if together:
            frame += packet(body, ordinary=True)
        part = frame[: len(out) - start]
        out[start : start + len(part)] = part
    return out


GENERATORS = (
    Generator("lora-sf5-threefold", RATE, 375_000, (867_100_000, 868_500_000), transmissions),
)
