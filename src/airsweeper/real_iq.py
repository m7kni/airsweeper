"""Real low-IF input centred at a quarter of the ADC rate, as on an Airspy.

Use the two-real-sequences DFT identity. There is no time-domain analytic
signal, oscillator or inverse wideband transform. Only the forward transform
changes; the shared bank still owns its overlap, filters and phase correction.
"""

from __future__ import annotations

import numpy as np
from numpy.typing import NDArray
from scipy import fft

from airsweeper.stream_bank import IQ


def pack(samples: NDArray[np.float32]) -> IQ:
    """Pack whole ADC pairs as x[2n] - j*x[2n+1], at half the input rate."""
    if samples.ndim != 1 or samples.size % 2 or samples.dtype != np.float32:
        raise ValueError("expected pairs of real float32 ADC samples")
    return np.ascontiguousarray(samples).view(np.complex64).conj()


class RealForward:
    """Recover the positive ADC half as complex baseband in FFT order.

    The sample clock of the enclosing bank is half the ADC rate. Start each
    frame on a multiple of four ADC samples so the quarter-rate LO has zero
    initial phase. The bank's default even guard and hop satisfy this.
    """

    def __init__(self, size: int) -> None:
        if size < 2 or size % 2:
            raise ValueError("need an even number of packed samples")
        # Z = E - jO and conj(Z[-k]) = E + jO. Recover X = E + exp(-j*pi*k/N) O.
        turn = 1j * np.exp((-1j * np.pi / size) * np.arange(size))
        self._direct = ((1 + turn) * 0.5).astype(np.complex64)
        self._image = ((1 - turn) * 0.5).astype(np.complex64)

    def __call__(self, frame: IQ) -> IQ:
        if frame.shape != self._direct.shape:
            raise ValueError("wrong packed FFT size")
        spectrum = fft.fft(frame)
        # Ignore ADC DC, not the centre of the wanted RF band. Do not clear
        # Z[0] before separating the two real sequences at the other bins.
        image = spectrum[:0:-1].conj()
        image *= self._image[1:]
        spectrum *= self._direct
        spectrum[1:] += image
        spectrum[0] = 0
        return np.fft.fftshift(spectrum)
