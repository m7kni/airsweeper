"""Invented LE 1M bursts. Bluetooth Core 5.4, Vol 6, Parts A §3 and B §2.1.

Only the common advertising prefix is meaningful. Random modulation fills the
rest of the airtime without constructing a message or a device identity.
"""

from __future__ import annotations

import numpy as np

from airsweeper.synth.base import IQ, Generator, gfsk, random_bits


def make(
    rng: np.random.Generator,
    seconds: float,
    *,
    prefix: bytes = b"\xaa\xd6\xbe\x89\x8e",
    deviation_hz: float = 250_000,
) -> IQ:
    rate = 4_000_000
    iq = np.zeros(round(rate * seconds), np.complex64)
    start = int(rng.integers(1_000, 2_000))
    sync = np.unpackbits(np.frombuffer(prefix, dtype=np.uint8), bitorder="little")
    while start < iq.size:
        bits = np.concatenate((sync, random_bits(rng, 8 * int(rng.integers(11, 43)))))
        burst = gfsk(bits, 4, rate, deviation_hz, 0.5)
        iq[start : start + burst.size] = burst[: iq.size - start]
        start += int(rng.integers(400_000, 440_001))
    return iq


# The other two primary channels do not form a regular raster with channel 37.
# Include spectrum outside the channel so that the survey can distinguish
# a 2 MHz channel burst from a pulse across the whole recording.
GENERATORS = (
    Generator(
        "ble-adv", 4_000_000, 1_000_000, (2_402_000_000, 2_402_000_000), make, min_rate_hz=4_000_000
    ),
)
