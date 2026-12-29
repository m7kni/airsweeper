"""Burst boundaries and signal projections for packet detectors."""

import numpy as np
from numpy.typing import NDArray


def burst_edges(active: NDArray) -> NDArray:
    """Return half-open runs, including those touching either end of the cut."""
    return np.flatnonzero(np.diff(active, prepend=False, append=False)).reshape(-1, 2)


def coherent_2fsk(iq: NDArray, rate: int, frequencies: NDArray) -> NDArray:
    """Project onto both fitted lines at modulation index one, high minus low."""
    base = iq * np.exp((-2j * np.pi / rate) * frequencies[:, None] * np.arange(len(iq)))
    low, high = (base / base.mean(axis=1)[:, None]).real
    return high - low
