"""CRC-checked myenergi RF packets, unmasked with the published XOR mask.

The RF length is not an Ethernet or UDP subpacket length. Decoded fields use
published Eddi, Zappi, Harvi and Libbi record layouts; unrecognised lengths
keep the checked frame and length without guessing a device or reading.
"""

from collections.abc import Iterator

import numpy as np
from numpy.typing import NDArray

from airsweeper.detectors import mains
from airsweeper.detectors.base import Context

NAME = "listen_mains"
VERSION = 3
MODES = ("mains-energy",)
CHECK = "myenergi CRC-16"
MIN_RATE = 200_000
LOOKAHEAD_S = 0.01
SEAM_S = mains.SAME_ONSET_S


def _fields(frame: bytes) -> dict:
    return mains.decode(frame) or {}


def read(
    iq: NDArray[np.complex64],
    rate: int,
    mode: str,
    *,
    context: Context | None = None,
    retain: bool = True,
    owned: tuple[int, int] | None = None,
) -> Iterator[tuple[float, str, dict]]:
    """Read one tuned cut. Pass the original recording context when processing windows."""
    if mode not in MODES or rate < MIN_RATE:
        return
    # Sweep evidence may fall back to measured for the confidence budget, but
    # the private reader still keeps every CRC-checked frame decoded.
    _, attempts = mains._budget(context or Context(0, rate, iq.size / rate))
    # Own each start in one second and look ahead by 10 ms to finish it.
    # Read slightly before an internal seam, but remember the last checked
    # onset so sampling differences do not turn it into a second report.
    head, end = owned if owned is not None else (0, iq.size)
    last: tuple[float, bytes] | None = None
    for first in range(head, end, rate):
        start = max(head, first - round(rate * SEAM_S))
        stop = min(end, first + rate)
        cut = iq[start : stop + round(rate * LOOKAHEAD_S)]
        previous = (last[0] - start / rate, last[1]) if last is not None else None
        for delay, frame in mains.packet_frames(
            cut,
            rate,
            attempts,
            stop=(stop - start) / rate,
            previous=previous,
        ):
            at = start / rate + delay
            last = at, frame
            item = _fields(frame) if retain else {}
            item["duration_s"] = (len(mains._PREFIX) + 8 * (len(frame) + 2)) / mains.BAUD
            yield at, CHECK, item
