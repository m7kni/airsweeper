"""Invented ORBCOMM STX timing, with random bits instead of traffic.

ORBCOMM System Overview, subscriber downlink: 4,800 bit/s symmetric DPSK.
The 600-byte frame and 24-byte broadcast sync follow listen_space.signalling.
The pulse shape and starting offset are fixture choices.
"""

from __future__ import annotations

import numpy as np

from airsweeper.synth.base import IQ, Generator, random_bits, rrc_taps, shape, unit


def downlink(
    rng: np.random.Generator, seconds: float, *, interval: int = 4800, corrupt: bool = False
) -> IQ:
    """Insert sync packets every interval bits, optionally damaging their check bytes."""
    size = round(seconds * 38400)
    bits = random_bits(rng, size // 8 + 2)
    for start in range(371, bits.size - 191, interval):
        packet = bytearray(rng.bytes(22))
        packet[0] = 0x65
        total = sum(packet)
        weighted = sum((22 - i) * byte for i, byte in enumerate(packet))
        packet.extend([(-total - weighted) % 256, (weighted + corrupt) % 256])
        bits[start : start + 192] = np.unpackbits(
            np.frombuffer(packet, np.uint8), bitorder="little"
        )
    turns = np.cumsum(2.0 * bits - 1.0)
    symbols = np.exp(0.5j * np.pi * turns)
    return unit(shape(symbols, 8, rrc_taps(8, 0.4))[:size])


GENERATORS = (
    Generator("orbcomm", 38400, 6500, (137_200_000, 137_950_000), downlink, 2.2, raster_hz=2500),
)
