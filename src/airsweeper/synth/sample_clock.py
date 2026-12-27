"""Invented clock leakage. Its position and period depend on the recording rate."""

import numpy as np

from airsweeper.synth.base import IQ


def clock_line(
    rate: int, seconds: float, offset_hz: float, *, depth: float = 0.02, period: int = 2048
) -> IQ:
    """Make a steady tone with a small periodic change in gain."""
    sample = np.arange(round(seconds * rate))
    gain = 1 + depth * np.sin(2 * np.pi * sample / period)
    return (0.1 * gain * np.exp(2j * np.pi * offset_hz * sample / rate)).astype(np.complex64)
