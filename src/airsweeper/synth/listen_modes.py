"""Invented Mode S traffic for the private reader. ICAO Annex 10 IV and Doc 9871."""

import numpy as np

from airsweeper.synth import modes
from airsweeper.synth.base import bits_of


def position(odd, *, north=False):
    """One eighth of a turn from the equator (42 longitude zones), west."""
    y = ((1 if north else -1) * (60 - odd) % 8) << 14
    x = (-3 * (42 - odd) % 8) << 14
    level = (10000 + 1000) // 25
    altitude = ((level // 16) << 5) | 16 | (level % 16)
    return (11 << 51) | (altitude << 36) | (odd << 34) | (y << 17) | x


def squitter(payload, *, df=17, address=modes.AIRCRAFT[0], control=0, damaged=False):
    head = (df << 83) | (control << 80) | (address << 56) | payload
    return modes._frame(bits_of(head, 88), int(damaged))


def traffic(*frames):
    """An invented 4 MS/s channel, with a millisecond per frame."""
    samples = np.zeros(4000 * len(frames), dtype=np.complex64)
    for i, frame in enumerate(frames):
        wave = modes._pulses(frame)[::2]
        start = i * 4000 + 400
        samples[start : start + len(wave)] = wave
    return samples


def replies(*, repeat=False):
    address = modes.AIRCRAFT[0]
    identity = (1 << 11) | (1 << 3) | (1 << 12) | (1 << 10) | 1
    response = modes._frame(bits_of((5 << 27) | identity, 32), address)
    if repeat:
        radar = modes._frame(modes._acquisition(address)[:32], 17)
        return traffic(response, radar, modes._acquisition(address), response, response)
    return traffic(response, modes._acquisition(address), response)


def flight(df):
    name = int.from_bytes(np.packbits(modes._name()).tobytes())
    # 30 knots east, 40 south, descending two steps of 64 feet per minute.
    vector = (31 << 32) | (1 << 31) | (41 << 21) | (1 << 19) | (3 << 10)
    velocity = (19 << 51) | (1 << 48) | vector
    status = (28 << 51) | (1 << 48) | (1 << 32)
    return traffic(
        *(squitter(me, df=df) for me in (name, velocity, status, position(0), position(1)))
    )
