"""Invented weather fax: ITU-R M.1081 phasing and 120 lines/minute USB raster."""

import numpy as np
from numpy.typing import NDArray

from airsweeper.synth.base import IQ, fm


def geometry(ioc: int = 576) -> NDArray[np.uint8]:
    """An asymmetric grey ramp and rectangles, with genuine blank scan lines."""
    width = {576: 1809, 288: 904}[ioc]
    ramp = np.linspace(32, 224, width, dtype=np.uint8)
    pixels = np.tile(ramp, (14, 1))
    pixels[0, : width // 5] = 0
    pixels[1:6, width // 5 : width // 3] = 255
    pixels[6] = 255
    pixels[7:12, width // 2 : 4 * width // 5] = 0
    pixels[-1] = 0
    return pixels


def capture(pixels: NDArray[np.uint8], rate: int = 12000) -> IQ:
    """Encode supplied invented pixels, with APT tones and 30 seconds of phasing.

    The raster width selects IOC. Return one baseband transmission centred
    1900 Hz above the USB dial, with no recording or identity metadata.
    """
    rows, width = pixels.shape
    start_hz = {1809: 300, 904: 675}[width]
    apt_ticks = np.arange(5 * rate)
    start = ((apt_ticks * (2 * start_hz) // rate) % 2) * 800 - 400
    stop = ((apt_ticks * 900 // rate) % 2) * 800 - 400

    # The line boundary is in the middle of the 5% white pulse.
    position = (2 * np.arange(30 * rate)) % rate
    phasing = ((position * 40 < rate) | (position * 40 >= 39 * rate)) * 800 - 400
    ticks = np.arange((rows * rate + 1) // 2)
    image = pixels.ravel()[ticks * (2 * width) // rate] * (800 / 255) - 400
    return fm(np.concatenate((start, phasing, image, stop)), rate)
