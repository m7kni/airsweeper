"""IEC 62106 RDS and RDS2 fields from redsea (windytan/redsea src/station.cc)."""

import json
import math
import re
from datetime import datetime, timedelta

import numpy as np

from airsweeper.listen_bundled import run
from airsweeper.listen_readers import ReaderError

NAME = "listen_redsea"
VERSION = 4
MODES = ("rds2",)
CHECK = "RDS block checks and offset sequence"
_TMC_SCOPE = frozenset(("inter-road", "national", "regional", "urban"))


def _text(value, limit):
    if isinstance(value, str) and len(value) <= limit and value.isprintable() and value.strip():
        return value.strip()
    return None


def _int(value, low, high):
    return value if type(value) is int and low <= value <= high else None


def _hex(value, limit=16):
    if isinstance(value, str) and len(value) <= limit and re.fullmatch(r"[0-9a-fA-F]+", value):
        return value
    return None


def _service(record, fields):
    # Preserve bounded public service fields from checked RDS groups.
    group = record["group"]
    for source, target, limit, groups in (
        ("ps", "station_name", 8, ()),
        ("long_ps", "long_ps", 32, ("15A",)),
        ("prog_type", "programme_type", 32, ()),
        ("pty_name", "pty_name", 8, ("10A",)),
        ("country", "country", 32, ("1A",)),
        ("language", "language", 32, ("1A",)),
    ):
        name = _text(record.get(source), limit)
        if (not groups or group in groups) and name is not None:
            fields[target] = name
    if group in ("2A", "2B") and "programme_code" in fields:
        text = _text(record.get("radiotext"), 64 if group == "2A" else 32)
        if text is not None:
            fields["text"] = text
        if record.get("rt_ab") in ("A", "B"):
            fields["rt_ab"] = record["rt_ab"]
    clock = record.get("clock_time")
    if (
        group == "4A"
        and isinstance(clock, str)
        and re.fullmatch(
            r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:00(?:Z|[+-][0-9]{2}:[0-9]{2})", clock
        )
    ):
        try:
            stamp = datetime.fromisoformat(clock)
        except ValueError:
            pass
        else:
            fields["clock_time"] = clock
            offset = stamp.utcoffset() or timedelta(0)
            minutes = round(offset.total_seconds() / 60)
            if abs(minutes) <= 14 * 60 and minutes % 30 == 0:
                fields["lto_minutes"] = minutes
    for flag in ("tp", "ta", "is_music"):
        if isinstance(record.get(flag), bool):
            fields[flag] = record[flag]
    tmc_id = record.get("tmc_id")
    if group == "1A" and _int(tmc_id, 0, 4095) is not None:
        fields["tmc_id"] = tmc_id
    # Alternative FM frequencies: redsea emits MHz in alt_freqs or kHz in alt_frequencies_a.
    af = set()
    frequencies = record.get("alt_freqs")
    if isinstance(frequencies, list) and len(frequencies) <= 25:
        for mhz in frequencies:
            if type(mhz) in (int, float) and 87.6 <= mhz <= 107.9:
                tenth = round(mhz * 10)
                if math.isclose(mhz * 10, tenth, rel_tol=0, abs_tol=1e-6):
                    af.add(tenth * 100)
    frequencies_khz = record.get("alt_frequencies_a")
    if isinstance(frequencies_khz, list) and len(frequencies_khz) <= 25:
        for khz in frequencies_khz:
            if _int(khz, 87600, 107900) is not None and khz % 100 == 0:
                af.add(khz)
    if af:
        fields["af_khz"] = sorted(af)

    other = record.get("other_network")
    if isinstance(other, dict):
        eon = {}
        pi = other.get("pi")
        if isinstance(pi, str) and re.fullmatch(r"0x[0-9a-fA-F]{4}", pi):
            eon["pi"] = pi[2:].upper()
        for key in ("tp", "ta", "has_linkage"):
            if isinstance(other.get(key), bool):
                eon[key] = other[key]
        for source, target, limit in (
            ("ps", "station", 8),
            ("prog_type", "programme_type", 32),
        ):
            value = _text(other.get(source), limit)
            if value is not None:
                eon[target] = value
        khz = _int(other.get("kilohertz"), 87600, 107900)
        if khz is not None and khz % 100 == 0:
            eon["kilohertz"] = khz
        linkage = _int(other.get("linkage_set"), 1, 4095)
        if linkage is not None:
            eon["linkage_set"] = linkage
        freqs = other.get("alt_frequencies")
        if isinstance(freqs, list) and len(freqs) <= 25:
            valid = sorted(
                {
                    value
                    for value in freqs
                    if _int(value, 87600, 107900) is not None and value % 100 == 0
                }
            )
            if valid:
                eon["af_khz"] = valid
        if eon:
            fields["eon"] = [eon]

    oda = record.get("open_data_app")
    if isinstance(oda, dict):
        app = {}
        for key, limit in (("oda_group", 4), ("app_name", 64)):
            value = _text(oda.get(key), limit)
            if value is not None:
                app[key] = value
        for key, low, high in (
            ("message", 0, 65535),
            ("channel", 0, 63),
            ("oda_aid", 0, 65535),
        ):
            value = _int(oda.get(key), low, high)
            if value is not None:
                app[key] = value
        for key in ("file_oda_data", "non_file_oda_data"):
            value = _hex(oda.get(key), 16)
            if value is not None:
                app[key] = value
        if app:
            fields["oda"] = app

    plus = record.get("radiotext_plus")
    if isinstance(plus, dict) and group not in ("3A",):
        tags = []
        raw_tags = plus.get("tags")
        if isinstance(raw_tags, list) and len(raw_tags) <= 4:
            for item in raw_tags:
                if not isinstance(item, dict):
                    continue
                kind = _text(item.get("content-type"), 64)
                data = _text(item.get("data"), 64)
                if kind is not None and data is not None:
                    tags.append({"content_type": kind, "text": data})
        rt_plus = {}
        for key in ("item_running",):
            if isinstance(plus.get(key), bool):
                rt_plus[key] = plus[key]
        toggle = _int(plus.get("item_toggle"), 0, 1)
        if toggle is not None:
            rt_plus["item_toggle"] = toggle
        if tags:
            rt_plus["tags"] = tags
        if rt_plus:
            fields["rt_plus"] = rt_plus

    tmc = record.get("tmc")
    if isinstance(tmc, dict):
        system = tmc.get("system_info")
        clear = {}
        encrypted = False
        if isinstance(system, dict):
            info = {}
            if isinstance(system.get("is_encrypted"), bool):
                encrypted = system["is_encrypted"]
                info["encrypted"] = encrypted
            for key, low, high in (
                ("location_table", 0, 63),
                ("service_id", 0, 63),
                ("gap", 0, 32),
                ("ltcc", 0, 15),
                ("ltecc", 0, 255),
                ("encryption_id", 0, 31),
            ):
                value = _int(system.get(key), low, high)
                if value is not None and not (key == "location_table" and encrypted):
                    info[key] = value
            if isinstance(system.get("is_on_alt_freqs"), bool):
                info["is_on_alt_freqs"] = system["is_on_alt_freqs"]
            scope = system.get("scope")
            if isinstance(scope, list) and all(item in _TMC_SCOPE for item in scope):
                info["scope"] = sorted(set(scope))
            country = _text(system.get("country"), 64)
            if country is not None:
                info["country"] = country
            if info:
                clear["system_info"] = info
        message = tmc.get("message")
        if isinstance(message, dict):
            msg = {}
            if "encrypted_location" in message:
                encrypted = True
                msg["encrypted"] = True
            for key in ("event_codes", "supplementary_codes"):
                codes = message.get(key)
                if (
                    isinstance(codes, list)
                    and len(codes) <= 8
                    and all(_int(code, 0, 2047) is not None for code in codes)
                ):
                    msg[key] = codes
            for key, limit in (
                ("description", 256),
                ("urgency", 32),
                ("update_class", 32),
                ("speed_limit", 32),
                ("starts", 64),
                ("until", 64),
            ):
                value = _text(message.get(key), limit)
                if value is not None:
                    msg[key] = value
            if message.get("direction") in ("single", "both"):
                msg["direction"] = message["direction"]
            extent = message.get("extent")
            if isinstance(extent, str) and re.fullmatch(r"[+-][0-9]{1,2}", extent):
                msg["extent"] = extent
            if not encrypted:
                location = _int(message.get("location"), 0, 65535)
                if location is not None:
                    msg["location"] = location
            diversion = message.get("diversion_route")
            if (
                isinstance(diversion, list)
                and len(diversion) <= 8
                and all(_int(code, 0, 65535) is not None for code in diversion)
            ):
                msg["diversion_route"] = diversion
            if msg:
                clear["message"] = msg
        provider = _text(tmc.get("service_provider"), 8)
        if provider is not None:
            clear["service_provider"] = provider
        if clear:
            fields["tmc"] = clear

    rft = record.get("rft")
    if isinstance(rft, dict):
        safe = {}
        data = rft.get("data")
        if isinstance(data, dict):
            segment = {}
            for key, low, high in (("pipe", 0, 15), ("toggle", 0, 1), ("byte_address", 0, 2**20)):
                value = _int(data.get(key), low, high)
                if value is not None:
                    segment[key] = value
            if segment:
                safe["data"] = segment
        for section, keys in (
            ("file_info", (("version", 0, 7), ("id", 0, 63), ("size", 0, 2**32 - 1))),
            ("crc_info", (("crc_mode", 0, 7), ("chunk_address", 0, 511), ("crc16", 0, 65535))),
        ):
            source = rft.get(section)
            if isinstance(source, dict):
                part = {}
                for key, low, high in keys:
                    value = _int(source.get(key), low, high)
                    if value is not None:
                        part[key] = value
                if isinstance(source.get("has_crc"), bool):
                    part["has_crc"] = source["has_crc"]
                if part:
                    safe[section] = part
        if safe:
            fields["rft"] = safe


def read(iq, rate, mode):
    """Retain checked public service metadata and RDS2 stream metadata."""
    if mode not in MODES or rate < 200000:
        raise ValueError("expected a wide FM multiplex channel")
    step = 20 * rate
    for first in range(0, len(iq), step):
        # Give redsea a second to regain block sync at each internal cut.
        start = max(0, first - rate)
        x = iq[start : first + step + rate]
        if len(x) < 2:
            continue
        pcm = (np.angle(x[1:] * x[:-1].conj()) * 10000).astype("<i2")
        output = run(
            ["redsea", "--input", "mpx", "-r", str(rate), "--streams", "--time-from-start"],
            pcm.tobytes(),
        )
        for line in output.splitlines():
            if not line.strip():
                continue
            try:
                record = json.loads(line)
                stream = record["stream"]
                # The final group flushed at EOF has no time. Own it only
                # on the last cut, at the last retained sample.
                offset = float(record.get("time_from_start", (len(x) - 1) / rate))
                if (
                    type(stream) is not int
                    or not 0 <= stream <= 3
                    or not math.isfinite(offset)
                    or abs(offset) > 24
                ):
                    raise ValueError
                size = record.get("rft", {}).get("file_info", {}).get("size")
            except ValueError, KeyError, AttributeError, TypeError, OverflowError, RecursionError:
                raise ReaderError("invalid redsea group") from None
            pos = start + round(offset * rate)
            if not first <= pos < min(first + step, len(iq)):
                continue
            group = record.get("group")
            if not isinstance(group, str) or not re.fullmatch(r"(?:[0-9]|1[0-5])[AB]|C", group):
                continue
            fields = {
                "type": mode,
                "stream": stream,
                "group": group,
                "certainty": "decoded",
                "timing": "window",
            }
            pi = record.get("pi")
            if isinstance(pi, str) and re.fullmatch(r"0x[\da-fA-F]{4}", pi):
                fields["programme_code"] = pi
            _service(record, fields)
            if type(size) is int and 0 <= size <= 2**32 - 1:
                fields["transfer_bytes"] = size
            yield pos / rate, CHECK, fields
