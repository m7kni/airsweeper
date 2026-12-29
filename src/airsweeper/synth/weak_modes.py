"""Protocol-only amateur fixtures: FT4 (QEX 2020), JS8 normal (JS8Call genjs8)
and RADE V2 (rade_c rade_v2_ofdm.h). No speech or trained weights.
"""

import numpy as np
from scipy import signal

from airsweeper.synth.amateur import MESSAGE, RATE, ft_codeword, tone_slots
from airsweeper.synth.base import IQ, Generator, unit


def ft4(rng: np.random.Generator, seconds: float) -> IQ:
    bits = ft_codeword(MESSAGE, ft4=True).reshape(-1, 2)
    data = np.array([0, 1, 3, 2])[2 * bits[:, 0] + bits[:, 1]]
    tones = np.r_[
        0,
        [0, 1, 3, 2],
        data[:29],
        [1, 0, 2, 3],
        data[29:58],
        [2, 3, 1, 0],
        data[58:],
        [3, 2, 0, 1],
        0,
    ]
    return tone_slots(tones, seconds, 576, 1.0, 1.5, 7.5)


def js8(rng: np.random.Generator, seconds: float) -> IQ:
    tones = rng.integers(0, 8, 79)
    for start in (0, 36, 72):
        tones[start : start + 7] = [4, 2, 5, 6, 1, 3, 0]
    return tone_slots(tones, seconds, 1920, 2.0, 3.5, 15)


def rade(rng: np.random.Generator, seconds: float) -> IQ:
    """Fourteen random complex carriers, 16 ms useful and 4 ms prefix."""
    bins = np.zeros((int(seconds * 50) + 1, 128), complex)
    bins[:, 17:31] = rng.standard_normal((len(bins), 14)) + 1j * rng.standard_normal(
        (len(bins), 14)
    )
    symbols = np.fft.ifft(bins, axis=1)
    samples = np.column_stack([symbols[:, -32:], symbols]).ravel()[: round(seconds * 8000)]
    centred = samples * np.exp(-2j * np.pi * 1500 * np.arange(len(samples)) / 8000)
    return unit(signal.resample_poly(centred, 3, 2)[: round(seconds * RATE)])


GENERATORS = (
    Generator("ft4", RATE, 83.3, (28_180_000, 28_183_000), ft4, 6.0, (MESSAGE, "TEST1")),
    Generator("js8", RATE, 50.0, (28_078_000, 28_081_000), js8, 8.0),
    Generator("freedv-rade", RATE, 875, (28_330_000, 28_333_000), rade, 2.0),
)
