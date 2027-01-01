"""Optional decoding of checked ACARS applications, independent of offline mode dispatch."""

import json
import math
import re
import subprocess
import tempfile

from airsweeper import decoder_programs, diagnostics
from airsweeper.listen_readers import ReaderError

_ARINC622 = re.compile(r"/?(?:[A-Z0-9]{4}|[A-Z0-9]{7})\.(?:ADS|DIS|AT1|CR1|CC1|DR1)\.")
_OHMA = re.compile(r"(?:/[A-Z0-9]{2}\.|/[A-Z0-9]{7}\.)?(?:OHMA|RYKO)")
_ADSC_FIX = {
    "basic_report",
    "emerg_basic_report",
    "lat_dev_change_event",
    "vspd_chg_event",
    "alt_range_event",
    "wpt_change_event",
}


def run(args, data, **settings):
    """Pass private bytes through pipes, not arguments, logs or persistent files."""
    with tempfile.TemporaryDirectory() as folder:
        try:
            return diagnostics.run_program(
                args,
                input=data,
                cwd=folder,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                env=diagnostics.decoder_env(HOME=folder, **settings),
                check=True,
                timeout=30,
            ).stdout
        except FileNotFoundError:
            raise ReaderError(f"{args[0]} is not on PATH") from None
        except OSError, subprocess.SubprocessError:
            raise ReaderError(f"{args[0]} failed") from None


def application_hint(item):
    """Recognise the envelopes supported by the helper before launching a child."""
    text, label = item.get("text", ""), item.get("label")
    sublabel = None
    if label == "H1":
        # Match the shipped helper's optional H1 sublabel and MFI prefixes.
        prefix = r"#[ -~]{2}B" if item["direction"] == "downlink" else r"- #[ -~]{2}"
        sublabel = re.match(prefix + r"(?:/[ -~]{2} )?", text)
        if sublabel:
            text = text[sublabel.end() :]
        if _OHMA.match(text):
            return "ohma"
    if label in ("B6", "BA", "A6", "AA", "H1") and _ARINC622.match(text):
        return "arinc622"
    if label == "MA" or (sublabel and re.match(r"(?:T[0-3.-][0-3]|[FKSAYX][0-9A-F]{3})", text)):
        return "miam"
    return None


def _finite(value):
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("non-finite number")
    return number


def _fields(parent, key):
    child = parent.get(key)
    return child if isinstance(child, dict) else {}


def _miam_failed(message):
    # libacars emits err only on failure. A body CRC error and the body bytes
    # can occur together in data.{acars,non_acars}.message in both v1 and v2.
    pending = [message]
    while pending:
        node = pending.pop()
        if isinstance(node, dict):
            if "err" in node:
                return True
            pending.extend(node.values())
        elif isinstance(node, list):
            pending.extend(node)
    return False


def _miam_data(data):
    # Project metadata, not arbitrary file data, even if it looks printable.
    names = (
        "pdu_len",
        "aircraft_id",
        "msg_num",
        "ack_required",
        "compression",
        "encoding",
        "app_type",
    )
    result = {k: data[k] for k in names if k in data and type(data[k]) in (str, int, bool)}
    for key, identifiers in (("acars", ("label", "sublabel", "mfi")), ("non_acars", ("app_id",))):
        app = _fields(data, key)
        if app:
            result[key] = {k: app[k] for k in identifiers if isinstance(app.get(k), str)}
    return result


def _miam(message):
    if _miam_failed(message):
        return None
    core = _fields(_fields(message, "single_transfer"), "miam_core")
    if core:
        if "data" in core:
            if not (data := _fields(core, "data")):
                return None
            core = {k: core[k] for k in ("version", "pdu_type") if k in core}
            core["data"] = _miam_data(data)
        return {"single_transfer": {"miam_core": core}}
    if segment := _fields(message, "file_segment"):
        return {
            "file_segment": {k: v for k, v in segment.items() if k in {"file_id", "segment_id"}}
        }
    for key in (
        "file_transfer_request",
        "file_transfer_accept",
        "file_transfer_abort",
        "file_xoff_ind",
        "file_xon_ind",
    ):
        if control := _fields(message, key):
            return {key: control}
    return None


def adsc_fix(envelope):
    """Lift a reported aircraft fix, not a waypoint or a future projection."""
    tags = _fields(envelope, "adsc").get("tags")
    if not isinstance(tags, list):
        return {}
    for tag in tags:
        if not isinstance(tag, dict):
            continue
        for key in (key for key in tag if key in _ADSC_FIX):
            report = _fields(tag, key)
            lat, lon, alt = (report.get(name) for name in ("lat", "lon", "alt"))
            if (
                type(lat) in (int, float)
                and abs(lat) <= 90
                and type(lon) in (int, float)
                and abs(lon) <= 180
                and report.get("pos_accuracy_nm") != -1
            ):
                fix = {"latitude": lat, "longitude": lon}
                if type(alt) is int and -131072 <= alt <= 131068:
                    fix["altitude_m"] = alt * 0.3048  # ARINC 622 reports feet.
                return fix
    return {}


def application(item, *, optional=False):
    """Read only the accepted application node, never the helper's echoed input."""
    decoded, _ = _application(item, optional=optional)
    return decoded


def packet_application(item):
    """Return accepted fields and whether the helper identified an opaque OHMA envelope."""
    return _application(item, optional=True)


def _application(item, *, optional):
    hint = application_hint(item)
    text = item.get("text", "")
    if not hint or item.get("more") or not text.isascii() or not text.isprintable():
        return None, False
    if optional and not decoder_programs.find("decode_acars_apps"):
        return None, False
    direction = "d" if item["direction"] == "downlink" else "u"
    try:
        raw = run(
            ["decode_acars_apps"], f"{direction} {item['label']} {text}\n".encode(), LA_JSON="1"
        )
        echo, separator, payload = raw.partition(b"\n")
        if echo != text.encode() or not separator:
            raise ReaderError("invalid libacars output")
        if not payload.strip():
            return None, False
        try:
            tree = json.loads(payload, parse_float=_finite, parse_constant=_finite)
        except ValueError, RecursionError:
            raise ReaderError("invalid libacars JSON") from None
        if not isinstance(tree, dict):
            raise ReaderError("invalid libacars JSON")
    except ReaderError:
        if optional:
            return None, False  # An unavailable helper cannot invalidate a checked link.
        raise
    app = _fields(tree, hint)
    if hint == "arinc622" and app.get("crc_ok") is True:
        for key in ("adsc", "cpdlc"):
            if _fields(app, key).get("err") is False:
                return {"application": key, hint: app}, False
    elif hint == "miam" and app and (miam := _miam(app)):
        return {"application": "miam", hint: miam}, False
    elif hint == "ohma":
        if app.keys() & {"sym_key", "iv", "signature", "encrypted", "protected", "octet_string"}:
            return None, True
        if (
            type(app.get("err")) is int
            and app["err"] == 0
            and not app.get("msg_seq")
            and not app.get("msg_total")
            and isinstance(app.get("version"), str)
            and isinstance(app.get("text"), str)
        ):
            return {"application": "ohma", hint: app}, False
    return None, False
