"""dPMR traffic signalling, ETSI TS 102 658 V2.5.1, clauses 5 to 7 and 11."""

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
    fields = {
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
    if fields["version"] == 3:
        fields.update(protection="scrambled", encrypted=False)
    return fields


def _header(raw: bytes) -> dict | None:
    # Tables 5.4 and 5.14: a Communications Start or Disconnect Request.
    message_type = raw[0] >> 4
    if message_type not in (0, 2):
        return None
    value = int.from_bytes(raw)
    source, destination = value >> 28 & 0xFFFFFF, value >> 52 & 0xFFFFFF
    fields = {
        "type": "header",
        "variant": "disconnect-request" if message_type else "communications-start",
        "frame_hex": raw.hex(),
        "source": source,
        "destination": destination,
        "communications_mode": value >> 25 & 7,
        "version": value >> 23 & 3,
        "format": value >> 21 & 3,
        "emergency_priority": bool(value & (1 << 20)),
        "parties": [
            {"scheme": "dpmr-radio", "role": "sender", "value": str(source)},
            {"scheme": "dpmr-radio", "role": "receiver", "value": str(destination)},
        ],
    }
    if message_type == 0:
        fields.update(message_information_type=value >> 16 & 7, message_detail=value >> 8 & 255)
    if fields["version"] == 3:
        fields.update(protection="scrambled", encrypted=False)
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


def _slow(fields: dict) -> None:
    mode, value = fields["communications_mode"], fields["slow_data"]
    if mode == 1:
        # Table 5.94 gives the continuation flags, but no text or GPS encoding.
        fields["slow_data_ends"] = [bool(value & (1 << 17)), bool(value & (1 << 8))]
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


class _SlowData:
    """Join attached data bytes carried by later CCH slow-data frames."""

    FORMATS = (
        "status-text",
        "precoded",
        "free-text",
        "short-file",
        "user-1",
        "user-2",
        "user-3",
        "user-4",
    )
    GAP_S = 0.5

    def __init__(self):
        self.format: str | None = None
        self.expected = 0
        self.parts = bytearray()
        self.ids: dict[str, int] = {}
        self.last_time: float | None = None
        self.ready: dict = {}
        self.owner: dict | None = None
        self.previous_owner: dict | None = None
        self.previous_returned = False

    def _decode(self) -> dict:
        data = bytes(self.parts)
        out: dict = {}
        text = data.rstrip(b"\0 ")
        if (
            self.format in ("status-text", "free-text")
            and text
            and all(byte in (9, 10, 13) or 32 <= byte < 127 or byte >= 160 for byte in text)
        ):
            out["text"] = text.decode("latin-1")
            out["encoding"] = "latin-1" if any(b >= 128 for b in text) else "ascii"
        if self.format == "precoded" and data:
            out["status"] = data[0]
        from airsweeper import listen_dmr_data

        for offset in range(max(0, len(data) - 39)):
            if fix := listen_dmr_data.gps_text(data[offset : offset + 40]):
                fix.pop("position_format", None)
                out.update(fix)
                break
        return out

    def flush(self) -> dict:
        """Decode bytes received so far and clear the current fragment."""
        if not self.parts or self.format is None:
            self.parts.clear()
            return {}
        out = self._decode()
        self.parts.clear()
        return out

    def reset_scope(self) -> dict:
        """End the current call: flush its fragment and forget its identity."""
        flushed = self.flush()
        self.ids.clear()
        self.last_time = None
        self.owner = None
        return flushed

    def _scope(self, fields: dict, when: float | None = None) -> dict:
        """Flush the old fragment when the call identity or time changes."""
        roles = [role for role in ("source", "destination") if fields.get(role) is not None]
        changed = (
            when is not None and self.last_time is not None and when - self.last_time > self.GAP_S
        )
        for role in roles:
            if self.ids.get(role) not in (None, fields[role]):
                changed = True
        flushed = {}
        if changed:
            flushed = self.flush()
            self.ids.clear()
        for role in roles:
            self.ids[role] = fields[role]
        if when is not None:
            self.last_time = when
        return flushed

    def take_ready(self) -> dict:
        ready, self.ready = self.ready, {}
        return ready

    def take_previous_owner(self) -> dict | None:
        owner, self.previous_owner = self.previous_owner, None
        return owner

    def _feed_current(self, fields: dict) -> dict:
        mode, value = fields["communications_mode"], fields["slow_data"]
        if mode in (2, 3, 5) and value >> 11 == 3:
            code = value >> 7 & 15
            if code < len(self.FORMATS):
                self.format = self.FORMATS[code]
                self.expected = value & 63
                self.parts.clear()
                return self._decode() if self.expected == 0 else {}
            return {}
        if mode == 1 and self.expected and len(self.parts) < self.expected:
            for shift in (9, 0):
                self.parts.append(value >> shift & 255)
                if len(self.parts) >= self.expected:
                    out = self._decode()
                    self.parts.clear()
                    self.expected = 0
                    return out
        return {}

    def feed(self, fields: dict, when: float | None = None) -> dict:
        old_owner = self.owner
        previous = self._scope(fields, when)
        result = self._feed_current(fields)
        self.previous_returned = bool(previous)
        self.previous_owner = old_owner if previous else None
        self.owner = fields
        if previous:
            if result:
                self.ready.update(result)
            return previous
        return result


def new_state() -> _SlowData:
    """Return a persistent per-channel slow-data assembler for replay windows."""
    return _SlowData()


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
        for fields in (first, second):
            fields[role] = value
            fields["parties"] = [{"scheme": "dpmr-radio", "role": role, "value": str(value)}]
            _slow(fields)
        for offset, fields in ((12, first), (204, second)):
            yield (hit.at + offset * wave.sps) / wave.rate, fields


def frames(
    bank: radio.Bank,
    *,
    slow_state: _SlowData | None = None,
    base_sample: int = 0,
    owned: range | None = None,
    final: bool | None = None,
) -> Iterator[tuple[float, dict]]:
    symbols = bank.symbols(radio.NARROW)
    events = sorted(
        (*_payload(bank, symbols), *_boundaries(bank, symbols)),
        key=lambda row: row[0],
    )
    slow = slow_state if slow_state is not None else _SlowData()
    flush_end = owned is None if final is None else final
    rows: list[tuple[float, dict]] = []
    last_payload: dict | None = None
    for when, fields in events:
        sample = base_sample + round(bank.rate * when)
        if owned is not None and sample not in owned:
            rows.append((when, fields))
            continue
        if fields["type"] in ("header", "end"):
            owner = slow.owner
            flushed = slow.reset_scope()
            if flushed:
                target = owner if owner is not None else last_payload
                if target is not None:
                    target.update(flushed)
                else:
                    fields.update(flushed)
            rows.append((when, fields))
            last_payload = None
            continue
        result = slow.feed(fields, sample / bank.rate)
        if slow.previous_returned:
            slow.previous_returned = False
            owner = slow.take_previous_owner()
            if result:
                target = owner if owner is not None else last_payload
                if target is not None:
                    target.update(result)
                else:
                    fields.update(result)
            current = slow.take_ready()
            if current:
                fields.update(current)
        elif result:
            fields.update(result)
        rows.append((when, fields))
        last_payload = fields
    if flush_end:
        flushed = slow.flush()
        if flushed:
            target = slow.owner if slow.owner is not None else last_payload
            if target is not None:
                target.update(flushed)
    yield from rows
