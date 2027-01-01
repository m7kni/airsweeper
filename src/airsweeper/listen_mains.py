"""CRC-checked myenergi RF packets, without guessing the layouts of other lengths.

The RF length is not an Ethernet or UDP subpacket length. In particular the
Interceptor 0x3730 clamp layout is not a specification for a 38-byte RF frame.
Use the short Eddi record's published serial and the detector's proven radio
measurements. Leave the remaining wire bytes as received, not interpreted.
"""

from collections.abc import Iterator

import numpy as np
from numpy.typing import NDArray

from airsweeper.detectors import mains
from airsweeper.detectors.base import Context
from airsweeper.model import Certainty

NAME = "listen_mains"
VERSION = 2
MODES = ("mains-energy",)
CHECK = "myenergi CRC-16"
MIN_RATE = 200_000
LOOKAHEAD_S = 0.01
SEAM_S = mains.SAME_ONSET_S


def _fields(frame: bytes) -> dict:
    facts = mains._facts(frame)
    item: dict = {
        **facts,
        "frame_length": frame[0],
        "frame_hex": frame.hex(),
        "layout": "wire length and payload; preamble, sync and CRC removed",
    }
    measurements = []
    for name, value in facts.items():
        if name.startswith("voltage"):
            measurements.append({"name": name.removesuffix("_v"), "unit": "V", "value": value})
        elif name == "frequency_hz":
            measurements.append({"name": "frequency", "unit": "Hz", "value": value})
    if measurements:
        item["measurements"] = measurements
    # mqtt-energi, Eddi type 1: serial is at 0x1e relative to a length at
    # 0x18. Require both the established RF length and the type word.
    if frame[0] == 30 and frame[2] ^ 0x7D == 0x10 and frame[3] ^ 0x7C == 0x35:
        serial = int.from_bytes(bytes(frame[i] ^ (0x7F - i) for i in range(6, 10)), "little")
        if serial not in (0, 0xFFFFFFFF):
            item["device_type"] = "eddi"
            item["parties"] = [{"role": "device", "scheme": "mains-energy", "value": str(serial)}]
    return item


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
    certainty, attempts = mains._budget(context or Context(0, rate, iq.size / rate))
    if certainty != Certainty.DECODED:
        return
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
