"""dPMR traffic signalling, ETSI TS 102 658 V2.5.1, clauses 5 to 7 and 11."""

from collections.abc import Iterator

import numpy as np

from airsweeper.detectors import fourfsk as radio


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


def _header(raw: bytes) -> dict | None:
    # Table 5.4. The other FS1 message types do not share this layout.
    if raw[0] >> 4:
        return None
    value = int.from_bytes(raw)
    source, destination = value >> 28 & 0xFFFFFF, value >> 52 & 0xFFFFFF
    return {
        "type": "header",
        "variant": "communications-start",
        "frame_hex": raw.hex(),
        "source": source,
        "destination": destination,
        "communications_mode": value >> 25 & 7,
        "version": value >> 23 & 3,
        "format": value >> 21 & 3,
        "emergency_priority": bool(value & (1 << 20)),
        "message_information_type": value >> 16 & 7,
        "message_detail": value >> 8 & 255,
        "parties": [
            {"scheme": "dpmr-radio", "role": "sender", "value": str(source)},
            {"scheme": "dpmr-radio", "role": "receiver", "value": str(destination)},
        ],
    }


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
            if fields["communications_mode"] == 1:
                # Table 5.94 gives the continuation flags, but no text or GPS encoding.
                slow = fields["slow_data"]
                fields["slow_data_ends"] = [bool(slow & (1 << 17)), bool(slow & (1 << 8))]
            yield (hit.at + offset * wave.sps) / wave.rate, fields


def frames(bank: radio.Bank) -> Iterator[tuple[float, dict]]:
    symbols = bank.symbols(radio.NARROW)
    yield from sorted(
        (*_payload(bank, symbols), *_boundaries(bank, symbols)), key=lambda row: row[0]
    )
