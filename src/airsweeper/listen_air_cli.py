"""Explicit offline aviation readers and ICAO Annex 10 volume IV Mode S checks.

The wire contracts are dumpvdl2 2.7.0, dumphfdl 1.7.0, f00b4r0/acarsdec 4.7
and wiedehopf/readsb 3.16.23. dumphfdl clear payloads, positions, parties and
text are retained; the parked adapters keep measurements only.
"""

import json
import math
import re
import subprocess
from tempfile import TemporaryDirectory

from airsweeper import decoder_programs, diagnostics, listen_acars_apps
from airsweeper.listen_readers import ReaderError

VERSION = 2
OFFLINE_AVIATION = {
    "dumpvdl2": ("air_cli", 105000),
    "dumphfdl": ("air_cli", 12000),
    "acarsdec": ("air_cli", 48000),
    "readsb": ("air_cli", 2400000),
}
# All four tools omit rejected frames. Per-message errors are not failed frame totals.
COUNTED_MODES = frozenset()
_VERSIONS = {"dumpvdl2": "2.7.0", "dumphfdl": "1.7.0", "acarsdec": "4.7"}
_JSON_DEPTH = 64
_ACARS = [
    "-m",
    "4",
    "--sndfile",
    "file=/dev/stdin,subtype=2,endian=little",
    "--output",
    "json:file:path=-",
]
_READSB = [
    "--device-type",
    "ifile",
    "--ifile",
    "-",
    "--iformat",
    "SC16",
    "--no-interactive",
    "--no-fix",
    "--no-fix-df",
    "--raw",
]


class _Missing(ReaderError):
    """Distinguish an absent program from one that failed its probe."""


class _LimitExceeded(ValueError):
    """A decoded value exceeded a safe nesting or collection bound."""


def _invoke(mode, args, data=None):
    if not decoder_programs.find(mode):
        raise _Missing(f"{mode} missing from PATH; install it separately")
    try:
        if data is None:
            # Listing detectors must not initialise listen or its telemetry providers.
            with TemporaryDirectory() as folder:
                done = diagnostics.run_program(
                    [mode, *args],
                    check=True,
                    cwd=folder,
                    env=diagnostics.decoder_env(HOME=folder),
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    timeout=3,
                )
            return done.stdout + done.stderr

        from airsweeper.listen.decoder import capture

        return capture([mode, *args], input=data, timeout=60).stdout
    except subprocess.CalledProcessError as error:
        raise ReaderError(f"{mode} failed (exit {error.returncode})") from None
    except subprocess.TimeoutExpired:
        raise ReaderError(f"{mode} timed out") from None
    except OSError:
        raise ReaderError(f"{mode} could not start") from None


def require(mode):
    """Reject a missing or incompatible reader before an export creates files."""
    if mode not in OFFLINE_AVIATION:
        raise ValueError("unknown aviation reader")
    if mode == "readsb":
        # Some distribution builds have no version string. Require the file driver.
        help_text = _invoke(mode, ["--help"]).decode(errors="replace")
        switches = set(re.findall(r"--[a-z0-9-]+", help_text))
        if all(option in switches for option in _READSB if option.startswith("--")):
            return
    else:
        # acarsdec checks its optional libsndfile and JSON switches while parsing,
        # then exits at -V before opening input. The version alone is not enough.
        probe = [*_ACARS, "-V"] if mode == "acarsdec" else ["--version"]
        banner = _invoke(mode, probe).decode(errors="replace").lower()
        version = re.escape(_VERSIONS[mode])
        if re.search(rf"\b{mode} v?{version}(?:\s|$|-)", banner):
            return
    raise ReaderError(f"{mode} incompatible with offline input")


def status(mode):
    """Report optional program availability without disclosing its diagnostic text."""
    try:
        require(mode)
    except _Missing:
        return "missing"
    except ReaderError:
        return "incompatible"
    return "available"


def _input(mode, hz, part):
    import numpy as np

    if mode == "acarsdec":
        # AM envelope, four samples per 12 kHz input tick. Remove the carrier.
        samples = np.abs(part)
        samples -= samples.mean()
        # acarsdec measures the PCM level. Keep unit amplitude at full scale
        # across windows and saturate overloads rather than wrapping int16.
        np.clip(samples, -1, 1, out=samples)
        return _ACARS, np.rint(samples * 32767).astype("<i2").tobytes()
    else:
        samples = np.ascontiguousarray(part, dtype=np.complex64).view(np.float32)
        if mode == "readsb":
            args = _READSB
        else:
            args = ["--iq-file", "-", "--sample-format"]
            if mode == "dumpvdl2":
                args += ["S16_LE", "--oversample", "1"]
                frequency = str(hz)
            else:
                args += ["CS16", "--sample-rate", "12000"]
                frequency = f"{hz / 1000:.3f}"
            args += ["--centerfreq", frequency, "--output", "decoded:json:file:path=-", frequency]
    peak = max(abs(float(samples.min())), abs(float(samples.max())), 1e-12)
    return args, (samples * (32767 / peak)).astype("<i2").tobytes()


def _mode_s(line):
    import numpy as np

    from airsweeper.detectors.modes import REMAINDERS

    if not re.fullmatch(rb"\*(?:[0-9a-fA-F]{14}){1,2};", line):
        raise ValueError
    raw = bytes.fromhex(line[1:-1].decode())
    df = raw[0] >> 3
    if len(raw) != (14 if df >= 16 else 7):
        raise ValueError
    # Address parity replies need corroboration that raw stdout cannot supply.
    if df not in (11, 17, 18):
        return None
    bits = np.unpackbits(np.frombuffer(raw, np.uint8))
    if np.any((bits @ REMAINDERS[-bits.size :]) % 2):
        return None
    return "CRC-24", {"df": df}


def _measurement(mode, line):
    row = json.loads(line)
    if mode == "acarsdec":
        errors, level = row["error"], row["level"]
        if (
            type(errors) is not int
            or errors < 0
            or type(level) not in (float, int)
            or not math.isfinite(level)
        ):
            raise ValueError
        return None, {"errors": errors, "level_db": level}
    key = "bit_rate" if mode == "dumphfdl" else "burst_len_octets"
    header = row[mode.removeprefix("dump")]
    value = header[key]
    if type(value) is not int or value <= 0:
        raise ValueError
    fields = {key: value}
    # Keep only receiver measurements from the burst header, in the tool's
    # own units. Never copy the AVLC frame, LPDU or application fields.
    for name in ("sig_level", "noise_level", "freq_skew"):
        metric = header.get(name)
        if type(metric) in (int, float) and -(2**53) < metric < 2**53:
            fields[name] = metric
    return None, fields


def _clean_json(value, depth=0):
    """Copy decoded JSON values with finite numbers and bounded nesting."""
    if depth > _JSON_DEPTH:
        raise _LimitExceeded
    if value is None or type(value) in (str, int, bool):
        return value
    if type(value) is float:
        if not math.isfinite(value):
            raise ValueError
        return value
    if isinstance(value, list):
        if len(value) > 2048:
            raise _LimitExceeded
        return [_clean_json(item, depth + 1) for item in value]
    if isinstance(value, dict):
        if len(value) > 512:
            raise _LimitExceeded
        if not all(isinstance(key, str) for key in value):
            raise ValueError
        return {key: _clean_json(item, depth + 1) for key, item in value.items()}
    raise ValueError


def _hfdl_base(hfdl):
    bit_rate = hfdl["bit_rate"]
    if type(bit_rate) is not int or bit_rate <= 0:
        raise ValueError
    fields = {"bit_rate": bit_rate}
    for name in ("sig_level", "noise_level", "freq_skew"):
        metric = hfdl.get(name)
        if type(metric) in (int, float) and -(2**53) < metric < 2**53:
            fields[name] = metric
    return fields


def _hfdl_party(role, node):
    if not isinstance(node, dict):
        return None
    if node.get("type") == "Aircraft":
        info = node.get("ac_info")
        icao = info.get("icao") if isinstance(info, dict) else None
        if isinstance(icao, str) and re.fullmatch(r"[0-9A-Fa-f]{6}", icao):
            return {"role": role, "scheme": "icao24", "value": icao.upper()}
        ac_id = node.get("id")
        if type(ac_id) is int and 0 <= ac_id <= 255:
            return {"role": role, "scheme": "hfdl-ac", "value": str(ac_id)}
        return None
    if node.get("type") == "Ground station":
        gs_id = node.get("id")
        if type(gs_id) is int and 0 <= gs_id <= 255:
            return {"role": role, "scheme": "hfdl-gs", "value": str(gs_id)}
    return None


def _add_party(parties, party):
    if party is not None and party not in parties:
        parties.append(party)


def _hfdl_acars(acars, direction, parties):
    fields = {}
    if acars.get("err") is not False or acars.get("crc_ok") is not True:
        return fields
    block = acars.get("blk_id")
    if direction is None and isinstance(block, str) and len(block) == 1:
        direction = "downlink" if block.isdigit() else "uplink"
    if direction is not None:
        fields["direction"] = direction
    role = "sender" if direction == "downlink" else "receiver"
    registration = acars.get("reg")
    if isinstance(registration, str):
        tail = registration.strip().lstrip(".")
        if re.fullmatch(r"[A-Z0-9-]+", tail):
            fields["registration"] = tail
            _add_party(parties, {"role": role, "scheme": "registration", "value": tail})
    flight = acars.get("flight")
    if isinstance(flight, str) and flight.strip():
        fields["flight_id"] = flight.strip()
        _add_party(parties, {"role": role, "scheme": "flight", "value": fields["flight_id"]})
    for key, name in (
        ("mode", "mode"),
        ("label", "label"),
        ("blk_id", "block_id"),
        ("ack", "ack"),
        ("reassembly", "reassembly"),
        ("msg_num", "message_number"),
        ("msg_num_seq", "message_number_seq"),
        ("sublabel", "sublabel"),
        ("mfi", "mfi"),
    ):
        value = acars.get(key)
        if isinstance(value, str) and value:
            fields[name] = value
    if type(acars.get("more")) is bool:
        fields["more"] = acars["more"]
    text = acars.get("msg_text")
    if isinstance(text, str) and text:
        fields["text"] = text
    arinc = acars.get("arinc622")
    if isinstance(arinc, dict) and arinc.get("crc_ok") is True:
        adsc = arinc.get("adsc")
        cpdlc = arinc.get("cpdlc")
        if isinstance(adsc, dict):
            if adsc.get("err") is False:
                fields["application"] = "adsc"
                fields["arinc622"] = _clean_json(arinc)
                fix = listen_acars_apps.adsc_fix(fields["arinc622"])
                if fix:
                    fields.update(fix, position_format="hfdl")
        elif isinstance(cpdlc, dict):
            if cpdlc.get("err") is False:
                fields["application"] = "cpdlc"
                fields["arinc622"] = _clean_json(arinc)
        else:
            fields["arinc622"] = _clean_json(arinc)
    miam = acars.get("miam")
    if isinstance(miam, dict):
        projected = listen_acars_apps._miam(_clean_json(miam))
        if projected is not None:
            fields["application"] = "miam"
            fields["miam"] = projected
            if text := listen_acars_apps._miam_text(projected):
                fields["text"] = text
    ohma = acars.get("ohma")
    if isinstance(ohma, dict):
        if ohma.keys() & {"sym_key", "iv", "signature", "encrypted", "protected", "octet_string"}:
            fields.pop("text", None)
            fields["protected"] = True
        else:
            fields.pop("text", None)
            fields["application"] = "ohma"
            cleaned = _clean_json(ohma)
            fields["ohma"] = cleaned
            if (
                type(cleaned.get("err")) is int
                and cleaned["err"] == 0
                and isinstance(cleaned.get("text"), str)
                and cleaned["text"]
            ):
                fields["text"] = cleaned["text"]
    return fields


def _hfdl(line):
    row = json.loads(line)
    hfdl = row["hfdl"]
    if not isinstance(hfdl, dict):
        raise TypeError
    fields = _hfdl_base(hfdl)
    lpdu = hfdl.get("lpdu")
    if not isinstance(lpdu, dict) or not lpdu or lpdu.get("err") is not False:
        return None, fields
    kind = lpdu.get("type")
    if (
        not isinstance(kind, dict)
        or type(kind.get("id")) is not int
        or not isinstance(kind.get("name"), str)
    ):
        return None, fields
    decoded = {"lpdu_type": kind["name"], "lpdu_type_id": kind["id"]}
    parties = []
    src, dst = lpdu.get("src"), lpdu.get("dst")
    direction = None
    if isinstance(src, dict) and isinstance(dst, dict):
        if src.get("type") == "Aircraft":
            direction = "downlink"
            _add_party(parties, _hfdl_party("sender", src))
            _add_party(parties, _hfdl_party("receiver", dst))
        elif dst.get("type") == "Aircraft":
            direction = "uplink"
            _add_party(parties, _hfdl_party("sender", src))
            _add_party(parties, _hfdl_party("receiver", dst))
    if direction is not None:
        decoded["direction"] = direction
    info = lpdu.get("ac_info")
    if isinstance(info, dict):
        icao = info.get("icao")
        if isinstance(icao, str) and re.fullmatch(r"[0-9A-Fa-f]{6}", icao):
            decoded["icao"] = icao.upper()
            role = "sender" if direction == "downlink" else "receiver"
            _add_party(parties, {"role": role, "scheme": "icao24", "value": icao.upper()})
    if type(lpdu.get("assigned_ac_id")) is int:
        decoded["assigned_ac_id"] = lpdu["assigned_ac_id"]
    reason = lpdu.get("reason")
    if (
        isinstance(reason, dict)
        and type(reason.get("code")) is int
        and isinstance(reason.get("descr"), str)
    ):
        decoded["reason"] = {"code": reason["code"], "descr": reason["descr"]}
    hfn = lpdu.get("hfnpdu")
    if isinstance(hfn, dict) and hfn.get("err") is False and isinstance(hfn.get("type"), dict):
        hfn_type = hfn["type"]
        if type(hfn_type.get("id")) is int and isinstance(hfn_type.get("name"), str):
            decoded["hfnpdu"] = _clean_json(
                {key: value for key, value in hfn.items() if key != "acars"}
            )
            if hfn_type["id"] in (0xD1, 0xD5):
                flight = hfn.get("flight_id")
                if isinstance(flight, str) and flight.strip():
                    decoded["flight_id"] = flight.strip()
                pos = hfn.get("pos")
                if isinstance(pos, dict):
                    lat, lon = pos.get("lat"), pos.get("lon")
                    if (
                        type(lat) in (int, float)
                        and type(lon) in (int, float)
                        and -90 <= lat <= 90
                        and -180 <= lon <= 180
                    ):
                        decoded.update(latitude=lat, longitude=lon, position_format="hfdl")
            acars = hfn.get("acars")
            if isinstance(acars, dict):
                decoded.update(_hfdl_acars(acars, direction, parties))
    if parties:
        decoded["parties"] = parties
    fields.update(decoded)
    return "HFDL LPDU FCS", fields


def read(iq, rate, mode, *, hz):
    """Yield only checked formats or measurements, dated to the input window, not wall time."""
    if (
        mode not in OFFLINE_AVIATION
        or rate != OFFLINE_AVIATION[mode][1]
        or not math.isfinite(hz)
        or hz <= 0
    ):
        raise ValueError("expected a tuned aviation channel at its offline rate")
    require(mode)
    # Bound the process input. CLI wall-clock timestamps cannot locate frame starts
    # in a recording, so avoid overlapping windows and inventing duplicate events.
    step = rate * (2 if mode == "readsb" else 30)
    for start in range(0, len(iq), step):
        part = iq[start : start + step]
        args, data = _input(mode, hz, part)
        for line in _invoke(mode, args, data).splitlines():
            if not line.strip():
                continue
            try:
                if mode == "readsb":
                    event = _mode_s(line)
                elif mode == "dumphfdl":
                    event = _hfdl(line)
                else:
                    event = _measurement(mode, line)
            except _LimitExceeded:
                # One oversized record must not stop later records in the same window.
                continue
            except KeyError, TypeError, ValueError, OverflowError, RecursionError:
                raise ReaderError(f"{mode} invalid output") from None
            if event is not None:
                check, fields = event
                yield (
                    start / rate,
                    check,
                    {"timing": "window", "time_window_s": len(part) / rate, **fields},
                )
