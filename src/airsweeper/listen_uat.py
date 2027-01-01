"""Private UAT reader, ICAO Annex 10 volume III ch. 12, Doc 9861 Part I and RTCA DO-282B.

Read ADS-B state vectors and mode status, and FIS-B uplink headers and public
product text (RTCA DO-358). Keep Reed-Solomon-corrected bytes in ``frame_hex``
for every verified frame, including segmented FIS-B uplinks.
"""

from math import atan2, degrees, hypot

import numpy as np
from numpy.typing import NDArray

from airsweeper.detectors.aviation import UAT_BAUD, UAT_SPS, Uat, rs_correct

NAME = "listen_uat"
VERSION = 5
MODES = ("uat",)
COUNTED_MODES = frozenset(MODES)
CHECK = "Reed-Solomon"
_BASE40 = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ *"
_DLAC = "~ABCDEFGHIJKLMNOPQRSTUVWXYZ~\t~\n| !\"#$%&'()*+,-./0123456789:;<=>?"
_FIS_B_TEXT_PRODUCTS = frozenset({8, 11, 12, 13, 14, 15, 16, 17})


def _coordinates(lat, lon):
    scale = 360 / (1 << 24)
    return (
        lat * scale - (180 if lat > 1 << 22 else 0),
        lon * scale - (360 if lon > 1 << 23 else 0),
    )


def _velocity(frame, data):
    # The same bits carry two signed components in flight or speed and angle on the ground.
    state = frame[12] >> 6
    ns_or_speed = (frame[12] & 15) << 6 | frame[13] >> 2
    if state == 2:
        if ns_or_speed:
            data["speed_kmh"] = (ns_or_speed - 1) * 1.852
        angle_type = frame[13] & 3
        if angle_type:
            label = ("course_deg", "magnetic_heading_deg", "heading_deg")[angle_type - 1]
            data[label] = ((frame[14] << 1) | (frame[15] >> 7)) * 360 / 512
    elif state in (0, 1):
        factor = 4 if state == 1 else 1
        east = (frame[13] & 1) << 9 | frame[14] << 1 | frame[15] >> 7
        if ns_or_speed:
            data["north_velocity_kt"] = (ns_or_speed - 1) * factor * (-1 if frame[12] & 16 else 1)
        if east:
            data["east_velocity_kt"] = (east - 1) * factor * (-1 if frame[13] & 2 else 1)
        if ns_or_speed and east:
            n, e = data["north_velocity_kt"], data["east_velocity_kt"]
            data["speed_kmh"] = hypot(n, e) * 1.852
            if n or e:
                data["course_deg"] = degrees(atan2(e, n)) % 360
        if vertical := (frame[15] & 31) << 4 | frame[16] >> 4:
            data["vertical_rate_fpm"] = (vertical - 1) * (-64 if frame[15] & 32 else 64)
            data["vertical_rate_source"] = "barometric" if frame[15] & 64 else "geometric"


def _mode_status(frame, data):
    # DO-282B: three 16-bit words of base-40 digits, category first, then eight ID characters.
    words = [int.from_bytes(frame[start : start + 2]) for start in (17, 19, 21)]
    if all(word < 40**3 for word in words):
        digits = [word // divisor % 40 for word in words for divisor in (1600, 40, 1)]
        data["emitter_category"] = digits[0]
        chars = digits[1:]
        while chars and chars[-1] in (36, 37):  # padding
            chars.pop()
        if chars and all(c <= 36 for c in chars):
            name = "".join(_BASE40[c] for c in chars)
            if frame[26] & 2:  # CSID: callsign rather than flight plan ID
                data["callsign"] = name
            elif len(chars) == 4 and all(c < 8 for c in chars):
                data["squawk"] = name
    data.update(
        emergency_status=frame[23] >> 5,
        sil=frame[23] & 3,
        nac_p=frame[25] >> 4,
        nac_v=frame[25] >> 1 & 7,
    )


def _aircraft(frame: bytes) -> dict:
    kind, qualifier = divmod(frame[0], 8)
    address = frame[1:4].hex().upper()
    data = {
        "type": "uat",
        "variant": "ads-b",
        "payload_type": kind,
        "address_qualifier": qualifier,
        "frame_hex": frame.hex(),  # corrected payload, without FEC octets
    }
    # A TIS-B track number or a self-assigned address is not an ICAO address.
    if qualifier < 6 and address not in ("000000", "FFFFFF"):
        scheme = "icao24" if qualifier in (0, 2) else f"uat-{qualifier}"
        data["parties"] = [{"role": "sender", "scheme": scheme, "value": address}]
        if scheme == "icao24":
            data["icao"] = address
    if kind > 10:  # no assumed state vector layout for reserved messages
        return data
    # The first 47 state vector bits are a 23-bit latitude and a 24-bit longitude.
    lat, lon = divmod(int.from_bytes(frame[4:10], "big") >> 1, 1 << 24)
    nic = frame[11] & 15
    data["nic"] = nic
    if lat or lon or nic:
        latitude, longitude = _coordinates(lat, lon)
        data.update(position_format="uat", latitude=latitude, longitude=longitude)
    altitude = int.from_bytes(frame[10:12], "big") >> 4
    if altitude:
        data.update(
            altitude_m=((altitude - 1) * 25 - 1000) * 0.3048,
            altitude_source="geometric" if frame[9] & 1 else "barometric",
        )
    _velocity(frame, data)
    if kind in (1, 3):
        _mode_status(frame, data)
    return data


def _dlac_text(data: bytes) -> str:
    """Decode FIS-B 6-bit DLAC text, including the run-length space marker."""
    characters: list[str] = []
    tab = False
    for index, byte in enumerate(data):
        remainder = index % 3
        if remainder == 0:
            values = (byte >> 2,)
        elif remainder == 1:
            values = (((data[index - 1] & 3) << 4) | (byte >> 4),)
        else:
            values = (((data[index - 1] & 15) << 2) | (byte >> 6), byte & 63)
        for value in values:
            if tab:
                characters.append(" " * value)
                tab = False
            elif value == 28:
                tab = True
            else:
                characters.append(_DLAC[value])
    return "".join(characters).replace("~", "")


def _twgo_text(payload: bytes) -> str:
    """Read active text records from a FIS-B TWGO product body."""
    if len(payload) < 6 or payload[0] >> 4 != 2:
        return ""
    record_count = payload[1] >> 4
    offset = 6
    texts = []
    for _ in range(record_count):
        if offset + 5 > len(payload):
            break
        length = int.from_bytes(payload[offset : offset + 2], "big")
        if length < 5 or offset + length > len(payload):
            break
        if payload[offset + 4] & 4:  # report status: active
            text = _dlac_text(payload[offset + 5 : offset + length])
            if text:
                texts.append(text)
        offset += length
    return "\n".join(texts)


def _fis_b_product(apdu: bytes) -> dict | None:
    if len(apdu) < 2:
        return None
    product_id = (int.from_bytes(apdu[:2], "big") >> 2) & 0x7FF
    segmented = bool(apdu[1] & 2)
    product = {"product_id": product_id, "segmented": segmented}
    if segmented:
        return product
    time_option = (apdu[1] & 1) * 2 + (apdu[2] >> 7) if len(apdu) > 2 else 0
    header_bits = (28, 34, 37, 43)[time_option]
    payload_start = (header_bits + 7) // 8
    if len(apdu) <= payload_start:
        return product
    payload = apdu[payload_start:]
    if product_id == 413:
        text = _dlac_text(payload)
    elif product_id in _FIS_B_TEXT_PRODUCTS:
        text = _twgo_text(payload)
    else:
        text = ""
    if text:
        product["text"] = text
    return product


def _uplink(frame: bytes) -> dict:
    data = {"type": "uat", "variant": "ground", "slot_id": frame[6] & 31}
    data["frame_hex"] = frame.hex()  # corrected uplink payload, without FEC octets
    if frame[5] & 1:
        lat, lon = divmod(int.from_bytes(frame[:6]) >> 1, 1 << 24)
        latitude, longitude = _coordinates(lat, lon)
        data.update(ground_station_latitude=latitude, ground_station_longitude=longitude)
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
            break
        if header & 15 == 0 and (product := _fis_b_product(frame[offset : offset + size])):
            products.append(product)
        offset += size
    if products:
        data.update(variant="fis-b", products=products)
        texts = [product["text"] for product in products if product.get("text")]
        if texts:
            data["text"] = "\n".join(texts)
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
