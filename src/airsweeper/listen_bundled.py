"""Offline decoder helpers. Only checked ACARS application blocks are shared with harvest."""

import json
import math
import re
import subprocess
import tempfile

import numpy as np

from airsweeper import (
    decoder_programs,
    diagnostics,
    listen_dab_cli,
    listen_sonde_cli,
    listen_space_sniffers,
)
from airsweeper.listen_readers import ReaderError

VERSION = 1
OFFLINE_DECODERS = {
    "dab-cli": (listen_dab_cli.NAME, listen_dab_cli.RATE),
    **{
        mode: (command[0], listen_sonde_cli.RATE)
        for mode, command in listen_sonde_cli.IQ_PROGRAMS.items()
    },
    "iridium-sniffer": ("iridium-sniffer", 1000000),
    "inmarsat-sniffer": ("inmarsat-sniffer", 12000),
    "acars-apps": ("decode_acars_apps", 48000),
    "meshcore-soft": ("meshcore-phy", 250000),
    "rds2": ("redsea", 480000),
    "ft4-lib": ("decode_ft8", 12000),
    "ft8-lib": ("decode_ft8", 12000),
    "freedv-rade": ("rade_rx_iq", 12000),
}


def require(mode):
    program, _ = OFFLINE_DECODERS[mode]
    if mode in listen_sonde_cli.IQ_PROGRAMS:
        if not listen_sonde_cli.iq_program(mode):
            raise ReaderError(f"{program} missing: check PATH or AUTORX_DIR")
    elif mode in listen_space_sniffers.SNIFFERS:
        listen_space_sniffers.check_sniffer(program)
    elif mode == "dab-cli":
        status = listen_dab_cli.status()
        if status != "available":
            raise ReaderError(f"{program} {status}")
    elif not decoder_programs.find(program):
        raise ReaderError(f"{mode} needs {program} on PATH")


def read(iq, rate, mode, start, hz):
    """Run only the selected helper, even if both decoder suites are installed."""
    if mode == "dab-cli":
        yield from listen_dab_cli.read(iq, rate, mode)
        return
    if mode in listen_sonde_cli.IQ_PROGRAMS:
        yield from listen_sonde_cli.read(iq, rate, mode)
        return
    if mode in listen_space_sniffers.SNIFFERS:
        channel = "iridium" if mode == "iridium-sniffer" else "inmarsat-c"
        yield from listen_space_sniffers.read(iq, rate, channel, centre=hz)
        return
    require(mode)
    if mode == "rds2":
        from airsweeper import listen_redsea

        yield from listen_redsea.read(iq, rate, mode)
    elif mode == "acars-apps":
        from airsweeper import listen_acars

        for delay, check, fields in listen_acars.read(iq, rate, "acars", applications=False):
            # The explicit mode remains a presence-only check. Private packet
            # readers below have a different contract and keep the decoded fields.
            if application_hint(fields) == "arinc622" and (app := application(fields)):
                yield delay, check + " and ARINC 622 CRC", {"application": app["application"]}
    elif mode == "meshcore-soft":
        from airsweeper import listen_devices, listen_mesh

        rows = listen_devices._windows(iq, rate, "meshcore", "mesh", listen_mesh, soft=soft_words)
        for delay, check, fields, _, _ in rows:
            if fields["payload_checked"]:
                yield delay, check, {**fields, "decisions": "MeshCoreSniffer soft"}
    else:
        from airsweeper import listen_amateur

        if mode == "freedv-rade":
            yield from listen_amateur._observations(
                iq, rate, 30, lambda x: listen_amateur._rade(x, rate)
            )
        else:
            yield from listen_amateur._wsjt(iq, rate, mode, start, hz)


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


def soft_words(tones, cr):
    """Return eight SF8 nibbles per code block. The caller still checks the payload CRC."""
    powers = (np.abs(tones) ** 2).astype(np.float32)
    result = run(["meshcore-phy"], bytes([cr]) + powers.tobytes())
    if len(result) * (4 + cr) != len(tones) * 8 or any(x > 15 for x in result):
        raise ReaderError("invalid meshcore-phy output")
    return result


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


def _miam(message):
    # A single-transfer PDU's version/type and control fields are useful, but
    # arbitrary file data (including printable data) need not be clear text.
    core = _fields(_fields(message, "single_transfer"), "miam_core")
    if core:
        data = _fields(core, "data")
        if any("err" in node for node in (core, data, _fields(data, "message"))):
            return None
        if data:
            core["data"] = {
                k: v for k, v in data.items() if k not in {"text", "octet_string", "message"}
            }
        for key in ("ack", "aloha", "aloha_reply"):
            if "err" in _fields(core, key):
                return None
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
    hint = application_hint(item)
    text = item.get("text", "")
    if not hint or item.get("more") or not text.isascii() or not text.isprintable():
        return None
    if optional and not decoder_programs.find("decode_acars_apps"):
        return None
    direction = "d" if item["direction"] == "downlink" else "u"
    try:
        raw = run(
            ["decode_acars_apps"], f"{direction} {item['label']} {text}\n".encode(), LA_JSON="1"
        )
        echo, separator, payload = raw.partition(b"\n")
        if echo != text.encode() or not separator:
            raise ReaderError("invalid libacars output")
        if not payload.strip():
            return None
        try:
            tree = json.loads(payload, parse_float=_finite, parse_constant=_finite)
        except ValueError, RecursionError:
            raise ReaderError("invalid libacars JSON") from None
        if not isinstance(tree, dict):
            raise ReaderError("invalid libacars JSON")
    except ReaderError:
        if optional:
            return None  # An unavailable application helper cannot invalidate a checked link.
        raise
    app = _fields(tree, hint)
    if hint == "arinc622" and app.get("crc_ok") is True:
        for key in ("adsc", "cpdlc"):
            if _fields(app, key).get("err") is False:
                return {"application": key, hint: app}
    elif hint == "miam" and app and (miam := _miam(app)):
        return {"application": "miam", hint: miam}
    elif (
        hint == "ohma"
        and type(app.get("err")) is int
        and app["err"] == 0
        and not app.keys()
        & {"sym_key", "iv", "signature", "encrypted", "protected", "octet_string"}
        and not app.get("msg_seq")
        and not app.get("msg_total")
        and isinstance(app.get("version"), str)
        and isinstance(app.get("text"), str)
    ):
        return {"application": "ohma", hint: app}
    return None
