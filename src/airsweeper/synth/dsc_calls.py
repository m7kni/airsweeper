"""Invented ITU-R M.493-16 calls for the private reader. Never transmit them."""

from functools import reduce
from operator import xor

import numpy as np

from airsweeper.synth.base import IQ, fm
from airsweeper.synth.dsc import STATIONS, identity, symbol

RATE = 48_000


def routine(*, mf: bool = False) -> list[int]:
    """Request a reply on an invented working frequency or a VHF channel."""
    working = [2, 50, 0] if mf else [90, 0, 12]
    return [
        120,
        *identity(STATIONS[1]),
        100,
        *identity(STATIONS[0]),
        100,
        126,
        *working,
        126,
        126,
        126,
        117,
    ]


def alert_minutes() -> tuple[int, int]:
    """Draw two different invented offsets, in minutes, for the storage round trip."""
    south, west = np.random.default_rng(493).choice(np.arange(1, 60), 2, replace=False)
    return int(south), int(west)


def alert(*, minutes: int | None = None) -> list[int]:
    """Make a private distress fixture. Allow an invalid minute field for rejection tests."""
    south, west = alert_minutes()
    if minutes is None:
        minutes = south
    return [
        112,
        *identity(STATIONS[0]),
        101,
        30,
        minutes // 10,
        (minutes % 10) * 10,
        0,
        west,
        12,
        34,
        100,
        127,
    ]


def burst(
    message: list[int], *, mf: bool = False, bad_check: bool = False, damaged_copies: int = 0
) -> IQ:
    """Interleave DX and RX characters and optionally erase one or both copies."""
    end = message[-1]
    data = [message[0], *message, reduce(xor, message) ^ int(bad_check)]
    dx = [125] * 6 + data + [end, end]
    rx = list(range(111, 103, -1)) + data
    bits = [0, 1] * (100 if mf else 10)
    for index, (first, second) in enumerate(zip(dx, rx, strict=True)):
        for value, erase in (
            (first, index == 10 and damaged_copies >= 1),
            (second, index == 12 and damaged_copies == 2),
        ):
            word = symbol(value)
            if erase:
                word[-1] ^= 1
            bits.extend(word)
    levels = np.repeat(bits, RATE // (100 if mf else 1200))
    if mf:
        iq = fm(np.where(levels, -85.0, 85.0), RATE)
    else:
        audio = np.sin(np.cumsum(np.where(levels, 1300, 2100)) * (2 * np.pi / RATE))
        iq = np.exp(2j * audio).astype(np.complex64)
    return np.pad(iq, RATE // 10)
