"""dPMR traffic signalling, ETSI TS 102 658 V2.5.1, clauses 5 to 7 and 11
(cross-checked against DSheirer/sdrtrunk dPMR header and slow-data parsers).
"""

from collections.abc import Iterator

import numpy as np

from airsweeper.detectors import fourfsk as radio

VERSION = 2


def _checked(levels: np.ndarray, *, interleave: bool, crc: int, poly: int) -> bytes | None:
    seq = [1] * 9
    count = len(levels) * 2
    for n in range(count - 9):
        seq.append(seq[n] ^ seq[n + 4])
    bits = radio.bits_of_levels(levels) ^ np.array(seq)
    rows = bits.reshape(12, -1).T if interleave else bits.reshape(-1, 12)
    words = radio.number(rows)
    if any(radio._remainder(int(word), 4, 0x13) for word in words):
        return None
    raw = bytes(int(word) >> 4 for word in words)
    return raw if not radio._remainder(int.from_bytes(raw), crc, poly) else None


def _control(levels: np.ndarray) -> dict | None:
    if (raw := _checked(levels, interleave=True, crc=7, poly=0x89)) is None:
        return None
    value = int.from_bytes(raw)
    return {
        "type": "cch",
        "frame_hex": raw.hex(),
        "fn": value >> 46,
        "id_part": value >> 34 & 4095,
        "communications_mode": value >> 31 & 7,
        "version": value >> 29 & 3,
        "format": value >> 27 & 3,
        "emergency_priority": bool(value >> 26 & 1),
        "reserved": value >> 25 & 1,
        "slow_data": value >> 7 & 0x3FFFF,
    }


_ACK_TYPES = (
    "beacon-ack",
    "ack",
    "nack-resend",
    "nack-denied",
)


def _header(raw: bytes) -> dict | None:
    # Clauses 5.2.1 to 5.2.9 and tables 5.4, 5.14: Communications Start (0),
    # Connection Request / Short Data Delivery (1), Disconnect Request (2),
    # and Acknowledgement (3).
    message_type = raw[0] >> 4
    if message_type not in (0, 1, 2, 3):
        return None
    value = int.from_bytes(raw)
    source, destination = value >> 28 & 0xFFFFFF, value >> 52 & 0xFFFFFF
    mode = value >> 25 & 7
    version = value >> 23 & 3
    fmt = value >> 21 & 3
    mi_type = value >> 16 & 7
    mi_detail = value >> 8 & 255
    if message_type in (1, 3) and version != 0:
        return None
    if message_type == 0:
        variant = "communications-start"
    elif message_type == 1:
        if mode == 6 and fmt == 1 and mi_type == 0:
            variant = "short-data-delivery"
        elif mode < 6:
            variant = "connection-request"
        else:
            return None
    elif message_type == 2:
        variant = "disconnect-request"
    else:
        if mi_type >= len(_ACK_TYPES) or not mi_detail:
            return None
        variant = "acknowledgement"
    fields: dict = {
        "type": "header",
        "variant": variant,
        "frame_hex": raw.hex(),
        "source": source,
        "destination": destination,
        "communications_mode": mode,
        "version": version,
        "format": fmt,
        "emergency_priority": bool(value & (1 << 20)),
        "parties": [
            {"scheme": "dpmr-radio", "role": "sender", "value": str(source)},
            {"scheme": "dpmr-radio", "role": "receiver", "value": str(destination)},
        ],
    }
    if message_type in (0, 1, 3):
        fields.update(message_information_type=mi_type, message_detail=mi_detail)
    if message_type == 0 and mode in (2, 3) and version == 0 and mi_type == 1 and mi_detail == 0:
        fields.update(status_delivery=True, certainty="measured")
    elif variant == "short-data-delivery":
        fields.update(appended_data_count=(mi_detail >> 6) + 1, symbol_count=mi_detail & 63)
    elif variant == "acknowledgement":
        fields["acknowledgement_type"] = _ACK_TYPES[mi_type]
    if message_type in (1, 3):
        fields["certainty"] = "measured"
    return fields


def _end(raw: bytes) -> dict | None:
    value = int.from_bytes(raw)
    end_type, ack = value >> 22, value >> 20 & 3
    if end_type > 1 or ack > 1 or value >> 7 & 15:
        return None
    fields = {
        "type": "end",
        "frame_hex": raw.hex(),
        "ack_requested": bool(ack),
        "wait_code": value >> 16 & 15,
    }
    if end_type == 1:
        fields["status"] = value >> 11 & 31
    return fields


def _boundaries(bank: radio.Bank, symbols: radio.Symbols) -> Iterator[tuple[float, dict]]:
    wave = radio.NARROW
    # Clauses 11.5 and 11.6: two separately checked identical MI or END copies.
    for pattern, first, second, size, width, poly in (
        ("57FF5F75D577", 24, 96, 60, 8, 0x107),
        ("7DDFF5", 12, 30, 18, 7, 0x89),
    ):
        head = width == 8
        for hit in symbols.hits(radio.levels_of(pattern), 0.93):
            if not bank.on_channel(hit, 1500):
                continue
            a, b = symbols.read(hit, first, size), symbols.read(hit, second, size)
            if a is None or b is None:
                continue
            raw = _checked(a, interleave=head, crc=width, poly=poly)
            if raw is None or raw != _checked(b, interleave=head, crc=width, poly=poly):
                continue
            fields = _header(raw) if head else _end(raw)
            if fields:
                yield (hit.at + first * wave.sps) / wave.rate, fields


def _slow(fields: dict, buf: bytearray | None) -> bytearray | None:
    mode, value = fields["communications_mode"], fields["slow_data"]
    if mode == 1:
        # Table 5.94: two bytes per CCH, each preceded by a
        # CONT flag (1 = last byte of the current slow-data user sequence).
        ends = [bool(value & (1 << 17)), bool(value & (1 << 8))]
        fields["slow_data_ends"] = ends
        completed: list[bytes] = []
        if fields["version"] != 0 or fields["reserved"]:
            return None
        for byte, end in (((value >> 9) & 0xFF, ends[0]), (value & 0xFF, ends[1])):
            # A missing start or an overlong sequence is not a complete message.
            if buf is not None:
                if len(buf) == 256:
                    buf = None
                else:
                    buf.append(byte)
            if end:
                if buf:
                    completed.append(bytes(buf))
                buf = bytearray()
        if completed:
            fields.update(
                slow_data_messages=[item.hex() for item in completed], certainty="measured"
            )
        return buf
    elif mode in (2, 3, 5) and value >> 11 == 3:
        # Table 5.95: reserved high bits are zero and DP=3 marks a data frame.
        formats = (
            "status-text",
            "precoded",
            "free-text",
            "short-file",
            "user-1",
            "user-2",
            "user-3",
            "user-4",
        )
        code = value >> 7 & 15
        if code < len(formats):
            fields["attached_data"] = {
                "format": formats[code],
                "ends": bool(value & 64),
                "bytes": value & 63,
            }
    return None


class SlowData:
    """Assemble only checked CCH rows that the caller owns, in sample order."""

    def __init__(self) -> None:
        self._buffer: bytearray | None = None
        self._previous: tuple[float, int, int, int, int] | None = None
        self._parties: dict[str, int] = {}
        self._last_frame: str | None = None

    def accept(self, when: float, fields: dict) -> None:
        if fields["type"] != "cch":
            return
        fn = fields["fn"]
        role = "source" if fn >= 2 else "destination"
        value = fields[role]
        meta = (when, fn, fields["communications_mode"], fields["version"], fields["format"])
        if self._previous is not None:
            before, p_fn, p_mode, p_ver, p_fmt = self._previous
            elapsed = when - before
            # A slice can place a repeated hit just across the ownership seam.
            if 0 <= elapsed < 0.001 and self._last_frame == fields["frame_hex"]:
                return
            if (
                meta[2:] != (p_mode, p_ver, p_fmt)
                or fn != (p_fn + 1) % 4
                or abs(elapsed * radio.NARROW.baud - 192) > 2
                or self._parties.get(role, value) != value
            ):
                self._buffer = None
                self._parties.clear()
        self._previous = meta
        self._last_frame = fields["frame_hex"]
        self._parties[role] = value
        self._buffer = _slow(fields, self._buffer)


def _payload(bank: radio.Bank, symbols: radio.Symbols) -> Iterator[tuple[float, dict]]:
    wave = radio.NARROW
    for hit in symbols.hits(radio.levels_of(radio.DPMR_SYNC), 0.9):
        if not bank.on_channel(hit, 1500):
            continue
        a = symbols.read(hit, 12, 36)
        b = symbols.read(hit, 204, 36)
        if a is None or b is None:
            continue
        first, second = _control(a), _control(b)
        if not first or not second or first["fn"] not in (0, 2) or second["fn"] != first["fn"] + 1:
            continue
        if any(first[key] != second[key] for key in ("communications_mode", "version", "format")):
            continue
        role = "source" if first["fn"] else "destination"
        value = (first["id_part"] << 12) | second["id_part"]
        for offset, fields in ((12, first), (204, second)):
            fields[role] = value
            fields["parties"] = [{"scheme": "dpmr-radio", "role": role, "value": str(value)}]
            yield (hit.at + offset * wave.sps) / wave.rate, fields


def frames(bank: radio.Bank, *, assemble: bool = True) -> Iterator[tuple[float, dict]]:
    """Read checked frames; a windowed caller can assemble only its owned rows."""
    symbols = bank.symbols(radio.NARROW)
    slow = SlowData() if assemble else None
    for when, fields in sorted(
        (*_payload(bank, symbols), *_boundaries(bank, symbols)), key=lambda row: row[0]
    ):
        if slow is not None:
            slow.accept(when, fields)
        yield when, fields
