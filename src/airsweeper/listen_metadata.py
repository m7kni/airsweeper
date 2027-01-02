"""Normalise typed reader metadata without changing the event's identity."""

import math
import re

# Only public link fields with stable values belong in a payloadless identity.
# Do not add text, measurements, payload checksums or whole decoded dictionaries.
_PACKET_HEADERS = {
    "e9ca": ("type", "variant", "length", "body_length"),
    "knx-rf": ("header_hex", "security_control", "sequence_number"),
    "zigbee-subghz": ("header_hex",),
    "lorawan": ("header_hex", "port"),
    "vdl2": ("type", "control", "information_octets"),
    "nxdn-data": (
        "type",
        "variant",
        "opcode",
        "ran",
        "source",
        "destination",
        "cipher_type",
        "key_id",
        "blocks",
        "padding",
        "tx_fragment",
    ),
}


def packet_identity(mode: str, fields: dict) -> tuple | None:
    """Match checked frames in memory, never infer identity from an opaque body."""
    if frame := fields.get("frame_hex"):
        return mode, "frame", frame
    names = _PACKET_HEADERS.get(mode, ())
    values = tuple(fields.get(name) for name in names)
    if not values or all(value is None for value in values):
        return None
    if mode == "e9ca" and not fields.get("body_encrypted"):
        return None
    if mode in ("knx-rf", "zigbee-subghz", "lorawan") and not fields.get("header_hex"):
        return None
    if mode == "vdl2":
        parties = tuple((p["scheme"], p["role"], p["value"]) for p in fields.get("parties", ()))
        if not parties:
            return None
        values += (parties,)
    return mode, "header", values


def packet_tolerance(rate: int, mode: str) -> float:
    # A UAT frame can be substantially shorter than a millisecond.
    return rate / (10_000 if mode == "uat" else 1_000)


class PacketOnsets:
    """Index just the edge of one window, with constant work per lookup."""

    def __init__(self, tolerance: float) -> None:
        self.tolerance = tolerance
        self.width = math.ceil(tolerance)
        self.buckets: dict[tuple[tuple, int], tuple[int, int]] = {}

    def add(self, key: tuple, at: int) -> None:
        bucket = key, at // self.width
        low, high = self.buckets.get(bucket, (at, at))
        self.buckets[bucket] = min(low, at), max(high, at)

    def near(self, key: tuple, at: int) -> bool:
        bucket = at // self.width
        for i in (bucket - 1, bucket, bucket + 1):
            edge = self.buckets.get((key, i))
            # Inside the bucket even its furthest sample is within tolerance.
            # From outside, only its nearest endpoint can match.
            if edge and max(edge[0] - at, at - edge[1], 0) < self.tolerance:
                return True
        return False


def _parties(data, protocol, kind):
    mode = protocol.lower().replace("_", "-")

    def party(key, scheme, role):
        value = data.get(key)
        # DSD uses zero for an unknown call address. Keep the field but infer no party.
        if kind == "calls" and mode in ("dmr", "nxdn48", "nxdn96") and value in (0, "0"):
            return
        if type(value) in (str, int) and str(value).strip() and value != "unknown":
            yield {"scheme": scheme, "role": role, "value": str(value)}

    if mode.startswith(("dmr", "p25", "nxdn")):
        family = mode.split("-")[0]
        yield from party("source", family + "-radio", "sender")
        yield from party("talkgroup", family + "-group", "group")
        if kind == "calls" or data.get("group") is True:
            yield from party("destination", family + "-group", "group")
        elif data.get("group") is False:
            yield from party("destination", family + "-radio", "receiver")
    elif mode in ("pocsag", "flex"):
        yield from party("address", mode, "receiver")
    elif mode == "ermes":
        for value in data.get("addresses", ()):
            if type(value) is int and value >= 0:
                yield {"scheme": "ermes", "role": "receiver", "value": str(value)}
    elif mode == "ysf" and kind == "positions":
        # A checked source callsign and radio ID name the same sender in
        # different schemes. Keep both; owner ranking prefers the callsign.
        yield from party("source", "callsign", "sender")
        for key in ("source_id", "radio_id"):
            if sender := next(party(key, "ysf-radio", "sender"), None):
                yield sender
                break
    elif mode in ("aprs", "ax25", "fx25", "il2p", "d-star", "ysf", "m17"):
        yield from party("source", "callsign", "sender")
    elif mode == "ais":
        yield from party("mmsi", "mmsi", "sender")
    elif mode in ("ads-b", "adsb", "mode-s"):
        yield from party("icao", "icao24", "sender")
    elif mode in ("wmbus", "wmbus-c", "wmbus-t") and all(
        data.get(k) is not None for k in ("manufacturer", "address", "version", "medium")
    ):
        value = "/".join(str(data[k]) for k in ("manufacturer", "address", "version", "medium"))
        yield {"scheme": "wmbus", "role": "device", "value": value}


def _labels(item, *keys):
    if not isinstance(item, dict) or not all(
        isinstance(item.get(k), str) and item[k].strip() for k in keys
    ):
        raise ValueError("invalid reader label")
    return tuple(item[k] for k in keys)


def unconfirmed_sensor(protocol: str, fields: dict | None) -> bool:
    """A short check without the independent reports needed to identify a sensor."""
    if protocol not in ("sensor-rtl433", "tyre-rtl433") or not fields:
        return False
    decoded = fields.get("decoded")
    return fields.get("certainty") == "unconfirmed" or (
        isinstance(decoded, dict) and decoded.get("certainty") == "unconfirmed"
    )


# Only event provenance and the envelope belong outside decoded. In particular,
# fields promoted here would become independently searchable parties and readings.
_PARTIAL_KEYS = {
    "partial_decode",
    "decoded",
    "passed",
    "check",
    "certainty",
    "encrypted",
    "protected",
    "mode",
    "decoder",
    "decoder_version",
    "recording",
    "recording_uid",
    "receiver",
    "centre_hz",
    "sample_rate",
    "recording_start",
    "recording_samples",
    "recording_seconds",
    "recording_checksum",
    "utc",
    "start_utc",
    "frequency_hz",
    "mhz",
    "sample_offset",
    "event_index",
    "window_first",
    "window_samples",
    "window_width_hz",
    "measurement_window_s",
    "length_samples",
    "width_hz",
    "level_db",
    "snr_db",
    "duration_s",
    "seconds",
    "timing",
    "time_basis",
}


def _validate_content(value: object, *, allow_hex: bool = False) -> None:
    if isinstance(value, dict):
        if (
            value.keys()
            & {
                "partial_decode",
                "passed",
                "check",
                "checked",
                "parties",
                "party",
                "raw",
                "file",
                "image",
                "mp3",
            }
            or value.get("encrypted")
            or value.get("protected")
            or value.get("payload_state") in ("encrypted", "protected")
            or value.get("payload_checked")
            or value.get("security_mode")
            or value.get("air_interface_encryption")
            or value.get("certainty", "measured") not in ("unknown", "likely", "measured")
            or any(
                not isinstance(k, str) or k == "frame_hex" or (k.endswith("_hex") and not allow_hex)
                for k in value
            )
        ):
            raise ValueError("invalid partial content")
        for item in value.values():
            _validate_content(item, allow_hex=allow_hex)
    elif isinstance(value, list | tuple):
        for item in value:
            _validate_content(item, allow_hex=allow_hex)


def partial_packet(fields: dict, reason: str) -> dict:
    """Mark structural fields without carrying unchecked payload or promoted metadata."""
    return {
        "passed": False if reason == "check_failed" else None,
        "decoded": fields,
        "partial_decode": {"reason": reason, "fields": list(fields)},
    }


def partial_event(row: dict, kind: str = "messages", *, columns: dict | None = None) -> dict:
    """Validate a marked message before storage or replay, without projecting its payload.

    The reader supplies the actual check outcome, never a truthy description of
    a failed check. Keep uncertain addresses, fixes and clear text inside decoded.
    On replica import also supply the separate SQLite columns used by listen_fill.
    """
    marker = row.get("partial_decode")
    data = row.get("decoded")
    if (
        kind != "messages"
        or not isinstance(marker, dict)
        or marker.keys() - {"reason", "corrected", "fields"}
        or not isinstance(data, dict)
        or not data
        or row.keys() - _PARTIAL_KEYS
        or row.get("encrypted")
        or row.get("protected")
        or row.get("check") is not None
    ):
        raise ValueError("invalid partial event")
    reason = marker.get("reason")
    if (
        reason not in ("check_failed", "repeat_only", "no_check", "truncated")
        or "passed" not in row
        or row["passed"] is not (False if reason == "check_failed" else None)
    ):
        raise ValueError("inconsistent partial check")
    corrected = marker.get("corrected", 0)
    if type(corrected) is not int or corrected < 0:
        raise ValueError("invalid partial correction count")
    if "fields" in marker:
        names = marker["fields"]
        if (
            not isinstance(names, list)
            or not names
            or any(
                not isinstance(name, str) or not name.strip() or name not in data for name in names
            )
        ):
            raise ValueError("invalid partial field names")
    # Only the clear frame itself may contain raw octets. Do not let an
    # arbitrary nested field stand in for the retained frame.
    frame = None
    if "frame_hex" in data:
        raw = data["frame_hex"]
        if not isinstance(raw, str) or not re.fullmatch(r"[0-9a-fA-F]+", raw) or len(raw) % 2:
            raise ValueError("invalid partial frame")
        frame = raw.lower()
    _validate_content(
        {key: value for key, value in data.items() if key != "frame_hex"}, allow_hex=True
    )
    # The loader maps integer 0 to failed. A JSON boolean false would instead
    # become none. Never let inconsistent columns create unmarked projections.
    if columns is not None and (
        "passed" not in columns
        or columns["passed"] != row["passed"]
        or (columns["passed"] is not None and type(columns["passed"]) is not int)
        or columns.get("encrypted")
        or columns.get("raw") != frame
        or any(columns.get(k) is not None for k in ("check_kind", "text", "latitude", "longitude"))
    ):
        raise ValueError("inconsistent partial columns")
    certainty = row.get("certainty", data.get("certainty", "measured"))
    if certainty not in ("unknown", "likely", "measured"):
        raise ValueError("invalid partial certainty")
    return {**row, "certainty": certainty}


def weak_protection(data: object) -> bool:
    """Whether a decoded row carries tier-two obfuscation, scrambling, RAS or a default key."""
    if not isinstance(data, dict):
        return False
    for level in (data, data.get("decoded")):
        if not isinstance(level, dict):
            continue
        if (
            level.get("protection") in ("obfuscated", "scrambled")
            or level.get("key_source") in ("default", "published")
            or level.get("default_key") is True
            or level.get("algorithm") in ("basic", "Hytera basic")
        ):
            return True
    return False


def normalise(row: dict, protocol: str, kind: str, *, columns: dict | None = None) -> dict:
    if "partial_decode" in row:
        return partial_event(row, kind, columns=columns)
    data = row.get("decoded", row)
    facts = row.get("facts")
    if (isinstance(data, dict) and "partial_decode" in data) or (
        isinstance(facts, dict) and "partial_decode" in facts
    ):
        raise ValueError("misplaced partial marker")
    if not isinstance(data, dict):
        raise TypeError("expected decoded fields")
    result = row.copy()
    for key in (
        "decoder",
        "decoder_version",
        "width_hz",
        "level_db",
        "snr_db",
        "altitude_m",
        "speed_kmh",
        "course_deg",
        "parties",
        "measurements",
    ):
        if key in data and key not in result:
            result[key] = data[key]
    if "level_db" not in result and row.get("dbfs") not in ("", None):
        result["level_db"] = float(row["dbfs"])
    if "parties" not in result and (people := list(_parties(data, protocol, kind))):
        result["parties"] = people
    parties = set()
    for item in result.get("parties", []):
        _labels(item, "role")
        parties.add(_labels(item, "scheme", "value"))
    names = set()
    for item in result.get("measurements", []):
        name, _ = _labels(item, "name", "unit")
        if (
            name in names
            or type(item.get("value")) not in (int, float)
            or not math.isfinite(item["value"])
        ):
            raise ValueError("invalid measurement")
        if "party" in item and _labels(item["party"], "scheme", "value") not in parties:
            raise ValueError("unknown measurement party")
        names.add(name)
    return result


_DMR_IDENTITY = (
    *("colour", "slot", "source", "destination", "group", "application", "action", "request_id"),
    *("fix_time", "altitude_m", "speed_kmh", "course_deg", "result", "frame_hex", "blocks_hex"),
)


def names_radio(row: dict) -> bool:
    """The packet reader names the radio system or sender. The voice program names neither."""
    return row.get("colour") is not None or row.get("source") is not None


def same_dmr_report(a: dict, b: dict) -> bool:
    """Whether two position rows are one transmission. If in doubt they are not.

    A row holds its decoded fields with protocol, frequency_hz and at, its time in seconds.
    Protocol, place and every identity field in both rows must agree.

    - Two packet rows are one burst heard on neighbouring channels. The same reader made both,
      so a field in only one of them also makes them different.
    - A packet row and a voice row must be on one channel, as the voice program prints only the
      place. It has the packet's time, or the start of a transmission and its length in
      time_window_s. The packet must then lie inside, give or take a second at each end.
    - Two voice rows cannot be told apart from two reports.
    """
    named = names_radio(a) + names_radio(b)
    if (
        not named
        or a["protocol"] != b["protocol"]
        or any(abs(a[name] - b[name]) >= 1e-5 for name in ("latitude", "longitude"))
    ):
        return False
    shift = abs(a["frequency_hz"] - b["frequency_hz"])
    if named == 2:
        return (
            shift <= 12500
            and abs(a["at"] - b["at"]) <= 0.02
            and all(a.get(name) == b.get(name) for name in _DMR_IDENTITY)
        )
    packet, voice = (a, b) if names_radio(a) else (b, a)
    late, window = packet["at"] - voice["at"], voice.get("time_window_s")
    return (
        shift < 6250
        and (abs(late) <= 0.02 if window is None else -1 <= late <= window + 1)
        and all(
            packet[name] == voice[name]
            for name in _DMR_IDENTITY
            if packet.get(name) is not None and voice.get(name) is not None
        )
    )
