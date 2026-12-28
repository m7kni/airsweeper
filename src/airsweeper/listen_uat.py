"""Private UAT reader, ICAO Annex 10 volume III ch. 12 and Doc 9861 Part I.

Read ADS-B state vectors and the product headers of FIS-B uplinks (RTCA
DO-358). Do not interpret or retain the product bodies or segmented text.
"""

import numpy as np
from numpy.typing import NDArray

from airsweeper.detectors.aviation import UAT_BAUD, UAT_SPS, Uat, rs_correct

NAME = "listen_uat"
VERSION = 2
MODES = ("uat",)
COUNTED_MODES = frozenset(MODES)
CHECK = "Reed-Solomon"


def _aircraft(frame: bytes) -> dict:
    kind, qualifier = divmod(frame[0], 8)
    address = frame[1:4].hex().upper()
    data = {"type": "uat", "variant": "ads-b", "payload_type": kind, "address_qualifier": qualifier}
    # A TIS-B track number or a self-assigned address is not an ICAO address.
    if qualifier < 6 and address not in ("000000", "FFFFFF"):
        scheme = "icao24" if qualifier in (0, 2) else f"uat-{qualifier}"
        data["parties"] = [{"role": "sender", "scheme": scheme, "value": address}]
        if scheme == "icao24":
            data["icao"] = address
    if kind > 10:  # no assumed state vector layout for reserved messages
        return data
    # The first 47 bits are a 23-bit latitude and a 24-bit longitude.
    lat, lon = divmod(int.from_bytes(frame[4:10], "big") >> 1, 1 << 24)
    nic = frame[11] & 15
    data["nic"] = nic
    if lat or lon or nic:
        scale = 360 / (1 << 24)
        data.update(
            position_format="uat",
            latitude=lat * scale - (180 if lat > 1 << 22 else 0),
            longitude=lon * scale - (360 if lon > 1 << 23 else 0),
        )
    altitude = int.from_bytes(frame[10:12], "big") >> 4
    if altitude:
        data.update(
            altitude_m=((altitude - 1) * 25 - 1000) * 0.3048,
            altitude_source="geometric" if frame[9] & 1 else "barometric",
        )
    return data


def _uplink(frame: bytes) -> dict:
    data = {"type": "uat", "variant": "ground", "slot_id": frame[6] & 31}
    if not frame[6] & 0x20:  # application data invalid
        return data
    products = []
    offset = 8
    while offset + 2 <= len(frame):
        header = int.from_bytes(frame[offset : offset + 2], "big")
        size = header >> 7
        if not size:
            break
        offset += 2
        if offset + size > len(frame):
            return data
        if header & 15 == 0:  # FIS-B information frame
            apdu = frame[offset : offset + size]
            if size < 4:
                return data
            segmented = bool(apdu[1] & 2)
            time_option = (apdu[1] & 1) * 2 + (apdu[2] >> 7)
            header_bits = (28, 34, 37, 43)[time_option] + 20 * segmented
            if size <= (header_bits + 7) // 8:
                return data
            products.append(
                {
                    "product_id": (int.from_bytes(apdu[:2], "big") >> 2) & 0x7FF,
                    "segmented": segmented,
                }
            )
        offset += size
    if products:
        data.update(variant="fis-b", products=products)
    return data


class _Reader(Uat):
    """Use the sweep's timing search and slicing, retaining corrected words, not just counts."""

    def __init__(self, duration: float):
        self.duration = duration
        self.passed = self.failed = 0
        self.pending: int | None = None
        self.rows: list[tuple[float, str, dict]] = []

    def _bits(self, turn: NDArray[np.floating], start: int, kind: int, sync: NDArray) -> bytes:
        # The sweep tries sync hits in time order and skips the rest on success.
        # Keep a failure provisional while other phases of this symbol can pass.
        if self.pending is not None and start - self.pending > UAT_SPS:
            self.failed += 1
            self.pending = None
        self.start = start
        self.delay = start / (UAT_BAUD * UAT_SPS)
        # Do not count the zero fill of packbits as received bits at the end of a cut.
        available = min(
            (len(turn) - start + UAT_SPS - 1) // UAT_SPS,
            int((self.duration - self.delay) * UAT_BAUD),
        )
        return super()._bits(turn, start, kind, sync)[: max(0, available - 36) // 8]

    def _air(self, data: bytes) -> int:
        for size, checks in ((48, 14), (30, 12)):
            if len(data) >= size:
                word = rs_correct(data[:size], checks)
                if word and bool(word[0] >> 3) == (size == 48):
                    self._passed(_aircraft(word[:-checks]))
                    return size
        # With no corrected length, do not charge a cut long frame as a bad basic one.
        if len(data) >= 48 or (len(data) >= 30 and not data[0] >> 3):
            self.pending = self.start
        return 0

    def _ground(self, data: bytes) -> int:
        if len(data) < 552:
            return 0
        frame = bytearray()
        for row in range(6):
            word = rs_correct(data[row:552:6], 20)
            if word is None:
                self.pending = self.start
                return 0
            frame.extend(word[:72])
        self._passed(_uplink(bytes(frame)))
        return 552

    def _passed(self, fields: dict) -> None:
        self.pending = None
        self.passed += 1
        self.rows.append((self.delay, CHECK, fields))


def read(iq, rate, mode):
    """Yield checked packets from a channel centred on 978 MHz."""
    rows, _ = read_counted(iq, rate, mode)
    yield from rows


def read_counted(iq, rate, mode):
    """Return packets and final frame passes/failures, not individual RS block checks."""
    if mode not in MODES or rate < 1_300_000:
        raise ValueError("expected a UAT channel at 1.3 MS/s or above")
    duration = len(iq) / rate
    if duration * UAT_BAUD < 276:
        return [], (0, 0)
    reader = _Reader(duration)
    # The sweep searches windows of at least 300 bits; a basic frame has only 276.
    if duration * UAT_BAUD < 301:
        iq = np.pad(iq, (0, round(301 * rate / UAT_BAUD) - len(iq)))
    reader._messages(iq, rate)
    return reader.rows, (reader.passed, reader.failed + int(reader.pending is not None))
