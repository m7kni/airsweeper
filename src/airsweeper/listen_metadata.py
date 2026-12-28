"""Normalise typed reader metadata without changing the event's identity."""

import math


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


def normalise(row: dict, protocol: str, kind: str) -> dict:
    data = row.get("decoded", row)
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
