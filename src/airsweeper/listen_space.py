"""Offline open signalling. Keep external tools separate and discard their logs."""

import json
import math
import os
import shutil
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

from scipy.signal import resample_poly

from airsweeper import decoder_programs, listen_aero
from airsweeper.listen.decoder import capture
from airsweeper.listen_readers import ReaderError
from airsweeper.picture_rules import MIN_SATELLITE_FRAMES, SATELLITE_CHECK, SATELLITE_VARIANTS

NAME = "listen_space"
VERSION = 5
MODES = ("orbcomm", "inmarsat-c", listen_aero.MODE, "iridium", "sat-telemetry", "lrpt", "hrpt")

# A stalled tool may leave no diagnostic. Keep a time limit for those runs.
_TRY_SECONDS = 150
_TRIES = 6
_GNU_RADIO_BLOCK_ERROR = b"thread_body_wrapper :error: ERROR thread["
# iridium-extractor reserved 7.5 GiB on 24 processors, whatever its arenas and threads.
_MEMORY_GIB = {"iridium-extractor": 16}


class ReaderTimeout(ReaderError):
    """A satellite tool reached its time limit on every try."""


# The toolkit imports tables beside its parser. In isolated mode add only that
# installed directory, never the workspace, to the interpreter's search path.
_PARSER = """
import runpy, sys
from pathlib import Path
sys.argv.pop(0)
sys.path.insert(0, str(Path(sys.argv[0]).resolve().parent))
runpy.run_path(sys.argv[0], run_name='__main__')
"""


def _parse(args, work, data):
    parser = Path(shutil.which(args[0]) or args[0]).absolute()
    return _run(["python3", "-I", "-c", _PARSER, str(parser), *args[1:]], work, data)


def _clear(work, keep):
    """Remove what a stopped tool left behind, so that a later try cannot read it."""
    for path in work.iterdir():
        if path.name in keep:
            continue
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path)
        else:
            path.unlink()


def _offline_settings(program, work):
    if program == "gr_satellites":
        # Use the config file so the tool never has to parse a submit override.
        path = work / ".gr_satellites" / "config.ini"
        text = "[Groundstation]\nsubmit_tlm = false\n"
    elif program in ("satdump", listen_aero.PROGRAM):
        # SatDump 2.0 waits for its background orbital data retries before exiting.
        path = work / ".config" / "satdump" / "settings.json"
        text = json.dumps({"satdump_general": {"kepler_update_interval": {"value": "Never"}}})
    else:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _run(args, work, data=None):
    """Run one tool, starting it again only after a timeout. Every other failure is final."""
    program = args[0]
    command, settings = args, {}
    if program == listen_aero.PROGRAM:
        command = listen_aero.offline_command(args)
        settings = {
            "XDG_CONFIG_HOME": str(work / ".config"),
            "XDG_CACHE_HOME": str(work / ".cache"),
        }
    keep = {path.name for path in work.iterdir()}
    for left in reversed(range(_TRIES)):
        try:
            _offline_settings(program, work)
            done = capture(
                command,
                cwd=work,
                input=data,
                timeout=_TRY_SECONDS,
                restarted=left < _TRIES - 1,
                memory_gib=_MEMORY_GIB.get(program, 4),
                fatal_output=_GNU_RADIO_BLOCK_ERROR if program == "gr_satellites" else b"",
                # GNU Radio runs a thread per block. Without these, the address space it
                # reserves grows with the processors until a thread cannot start, and
                # then the tool can wait for that thread for ever.
                MALLOC_ARENA_MAX="2",
                OPENBLAS_NUM_THREADS="1",
                **settings,
            )
            break
        except subprocess.TimeoutExpired as exc:
            if not left:
                raise ReaderTimeout("satellite decoder timed out") from exc
            _clear(work, keep)
        except (OSError, subprocess.SubprocessError) as exc:
            raise ReaderError("satellite decoder failed") from exc
    output = done.stdout + done.stderr
    # SatDump 2.0 logs exceptions despite exiting zero. The 1.x offline
    # command also exits zero when a pipeline is missing from the build.
    if b"Error running command" in output or (
        args[0] == "satdump" and f"Pipeline {args[1]} does not exist!".encode() in output
    ):
        raise ReaderError("satellite decoder rejected input")
    return done.stdout


def _satdump_pipeline_args(pipeline, source, work, params):
    if pipeline == listen_aero.PIPELINE:
        # The file adapter has a fixed input name, rate and working directory.
        return [listen_aero.PROGRAM, pipeline]
    style = os.getenv("SATDUMP_PIPELINE_STYLE", "pipeline")
    if style == "pipeline":
        command = ["satdump", "pipeline"]
    elif style == "direct":
        command = ["satdump"]
    else:
        raise ReaderError("set SATDUMP_PIPELINE_STYLE to pipeline or direct")
    return [*command, pipeline, "baseband", str(source), str(work), *params]


def _checked(packet):
    total = acc = 0
    for byte in packet:
        total += byte
        acc += total
    return (total | acc) & 255 == 0


# Inmarsat-C System Definition Manual, SatDump pkt_structs.cpp: explicitly
# public all-ships and geographical SafetyNET calls. A FleetNET, system or
# group-provisioning address is not proof of a public broadcast.
PUBLIC_EGC = {
    0x00: (3, "EGC", "all_ships"),
    0x04: (7, "SafetyNET", "nav_met_rectangular"),
    0x13: (6, "SafetyNET", "coastal_warning"),
    0x14: (7, "SafetyNET", "distress_circular"),
    0x24: (7, "SafetyNET", "nav_met_circular"),
    0x31: (4, "SafetyNET", "navarea_metarea"),
    0x34: (7, "SafetyNET", "sar_rectangular"),
    0x44: (7, "SafetyNET", "sar_circular"),
}
_EGC_PRIORITIES = ("routine", "safety", "urgency", "distress")
# ORBCOMM STX ephemeris constants: Serial Interface Specification E80050015-Rev F
# via MIT fbieberly/ORBCOMM-receiver and SatDump module_orbcomm_plotter.cpp.
_ORBCOMM_MAX_R_M = 8378155.0
_ORBCOMM_MAX_V_M_S = 7700.0
_ORBCOMM_SCALE_20 = 1048576.0
_WGS84_A = 6378137.0
_WGS84_F = 1.0 / 298.257223563
_WGS84_E2 = _WGS84_F * (2.0 - _WGS84_F)


def _ecef_to_lla(x_m: float, y_m: float, z_m: float) -> tuple[float, float, float] | None:
    """Convert ECEF metres to WGS-84 (latitude_deg, longitude_deg, altitude_m)."""
    radius = math.sqrt(x_m * x_m + y_m * y_m + z_m * z_m)
    if not math.isfinite(radius) or radius < 1_000_000.0:
        return None
    p = math.hypot(x_m, y_m)
    lon = math.degrees(math.atan2(y_m, x_m))
    lat = math.atan2(z_m, p * (1.0 - _WGS84_E2)) if p > 0 else math.copysign(math.pi / 2, z_m)
    for _ in range(5):
        sin_lat = math.sin(lat)
        n = _WGS84_A / math.sqrt(1.0 - _WGS84_E2 * sin_lat * sin_lat)
        lat = math.atan2(z_m + _WGS84_E2 * n * sin_lat, p) if p > 0 else lat
    sin_lat = math.sin(lat)
    cos_lat = math.cos(lat)
    n = _WGS84_A / math.sqrt(1.0 - _WGS84_E2 * sin_lat * sin_lat)
    alt = (
        (p / cos_lat - n)
        if abs(cos_lat) > 1e-6
        else (abs(z_m) / abs(sin_lat) - n * (1.0 - _WGS84_E2))
    )
    return math.degrees(lat), lon, alt


def _orbcomm_ephemeris(packet: bytes) -> dict | None:
    """Decode a 24-byte Fletcher-16 checked ORBCOMM 0x1F ephemeris packet."""
    body = packet[2:22][::-1]
    gps_week = int.from_bytes(body[0:2], "big")
    gps_tow_s = int.from_bytes(body[2:5], "big")
    if gps_tow_s >= 604800:
        return None
    packed = int.from_bytes(body[5:20], "big")
    vz_raw = (packed >> 100) & 0xFFFFF
    vy_raw = (packed >> 80) & 0xFFFFF
    vx_raw = (packed >> 60) & 0xFFFFF
    z_raw = (packed >> 40) & 0xFFFFF
    y_raw = (packed >> 20) & 0xFFFFF
    x_raw = packed & 0xFFFFF
    x_m = 2.0 * x_raw * _ORBCOMM_MAX_R_M / _ORBCOMM_SCALE_20 - _ORBCOMM_MAX_R_M
    y_m = 2.0 * y_raw * _ORBCOMM_MAX_R_M / _ORBCOMM_SCALE_20 - _ORBCOMM_MAX_R_M
    z_m = 2.0 * z_raw * _ORBCOMM_MAX_R_M / _ORBCOMM_SCALE_20 - _ORBCOMM_MAX_R_M
    vx = 2.0 * vx_raw * _ORBCOMM_MAX_V_M_S / _ORBCOMM_SCALE_20 - _ORBCOMM_MAX_V_M_S
    vy = 2.0 * vy_raw * _ORBCOMM_MAX_V_M_S / _ORBCOMM_SCALE_20 - _ORBCOMM_MAX_V_M_S
    vz = 2.0 * vz_raw * _ORBCOMM_MAX_V_M_S / _ORBCOMM_SCALE_20 - _ORBCOMM_MAX_V_M_S
    fields = {
        "type": "orbcomm",
        "variant": "ephemeris",
        "scid": packet[1],
        "gps_week": gps_week,
        "gps_tow_s": gps_tow_s,
        "ecef_x_m": round(x_m, 2),
        "ecef_y_m": round(y_m, 2),
        "ecef_z_m": round(z_m, 2),
        "ecef_vx_m_s": round(vx, 3),
        "ecef_vy_m_s": round(vy, 3),
        "ecef_vz_m_s": round(vz, 3),
        "frame_hex": packet.hex(),
    }
    if (lla := _ecef_to_lla(x_m, y_m, z_m)) is not None:
        fields["latitude"] = round(lla[0], 5)
        fields["longitude"] = round(lla[1], 5)
        fields["altitude_m"] = round(lla[2], 1)
    return fields


def _public_egc(packet: bytes):
    if len(packet) < 10 or packet[7] != 0 or (spec := PUBLIC_EGC.get(packet[2])) is None:
        return None
    address_length, variant, service_name = spec
    end = 8 + address_length
    if len(packet) < end + 2 or packet[-2:] == bytes(2) or not _checked(packet):
        return None
    text = "".join(chr(byte & 0x7F) for byte in packet[end:-2])
    if any(not (ch.isprintable() or ch in "\r\n") for ch in text):
        return None
    ctrl = packet[3]
    priority = (ctrl >> 5) & 3
    return {
        "type": "inmarsat-c",
        "variant": variant,
        "descriptor": f"0x{packet[0]:02X}",
        "service": packet[2],
        "service_name": service_name,
        "priority": priority,
        "priority_name": _EGC_PRIORITIES[priority],
        "continuation": bool(ctrl & 0x80),
        "repetition": ctrl & 0x1F,
        "message_sequence": int.from_bytes(packet[4:6], "big"),
        "packet_sequence": packet[6],
        "presentation": 0,
        "address_hex": packet[8:end].hex(),
        "frame_hex": packet.hex(),
        "content": text.strip(),
        "certainty": "measured",
        "wire_check": "Fletcher-16",
    }


def _inmarsat_c_packets(frame: bytes):
    """Parse sequential Fletcher-16 checked Bulletin Board and EGC packets."""
    pos = 0
    while pos < len(frame):
        b0 = frame[pos]
        if b0 == 0x00:
            break
        if b0 >> 7 == 0:
            length = (b0 & 0x0F) + 1
        elif b0 >> 6 == 2:
            if pos + 2 > len(frame):
                break
            length = frame[pos + 1] + 2
        else:
            if pos + 3 > len(frame):
                break
            length = int.from_bytes(frame[pos + 1 : pos + 3], "big") + 3
        if length < 4 or pos + length > len(frame):
            break
        packet = frame[pos : pos + length]
        if b0 == 0x7D:
            if packet[-2:] == bytes(2) or not _checked(packet):
                break
            number = int.from_bytes(packet[2:4], "big")
            if number < 10000:
                yield {
                    "type": "inmarsat-c",
                    "variant": "bulletin",
                    "network_version": packet[1],
                    "frame": number,
                    "signalling_channels": packet[4] >> 2,
                    "satellite": packet[7] >> 6,
                    "station": packet[7] & 63,
                    "services": int.from_bytes(packet[9:11], "big"),
                    "frame_hex": packet.hex(),
                }
        elif b0 in (0xB0, 0xB1, 0xB2) and (fields := _public_egc(packet)) is not None:
            yield fields
        pos += length


def signalling(data, mode):
    """ORBCOMM STX system packets and Inmarsat-C bulletin and EGC packets."""
    size = 600 if mode == "orbcomm" else 640
    for start in range(0, len(data) - size + 1, size):
        frame = data[start : start + size]
        if mode == "orbcomm":
            at = 0
            while at < len(frame):
                kind = frame[at]
                length = 24 if kind in (0x65, 0x1F) else 12
                packet = frame[at : at + length]
                if kind in (0x65, 0x1C, 0x1F, 0x1B) and len(packet) == length and _checked(packet):
                    if kind == 0x65:
                        slot = packet[5]
                        yield {
                            "type": mode,
                            "variant": "sync",
                            "channel_hz": 137000000 + 2500 * (slot + 256 if slot <= 64 else slot),
                            "frame_hex": packet.hex(),
                        }
                    elif kind == 0x1C:
                        yield {
                            "type": mode,
                            "variant": "channel list",
                            "list_index": packet[1] & 15,
                            "channels": [
                                (int.from_bytes(packet[2:10], "little") >> shift) & 4095
                                for shift in range(48, -1, -12)
                            ],
                            "frame_hex": packet.hex(),
                        }
                    elif kind == 0x1F:
                        if (fields := _orbcomm_ephemeris(packet)) is not None:
                            yield fields
                    elif kind == 0x1B:
                        yield {
                            "type": mode,
                            "variant": "uplink info",
                            "list_index": packet[1] & 15,
                            "list_total": packet[1] >> 4,
                            "frame_hex": packet.hex(),
                        }
                at += length
        else:
            yield from _inmarsat_c_packets(frame)


def _one(work, suffix):
    paths = list(work.glob("*" + suffix))
    if len(paths) != 1:
        raise ReaderError("expected one satellite output")
    return paths[0]


def _aero(iq, rate):
    from math import gcd

    if rate <= 0 or iq.ndim != 1:
        raise ValueError("expected one tuned Aero channel at a positive sample rate")
    if not iq.size:
        return
    duration = iq.size / rate
    target = listen_aero.SAMPLE_RATE
    common = gcd(rate, target)
    if rate != target:
        iq = resample_poly(iq, target // common, rate // common)
    with TemporaryDirectory() as tmp:
        work = Path(tmp)
        source = work / listen_aero.INPUT
        iq.astype("<c8", copy=False).tofile(source)
        _run(_satdump_pipeline_args(listen_aero.PIPELINE, source, work, ()), work)
        count = listen_aero.count_output(work)
    if count:
        yield (
            0.0,
            "Aero signal unit CRC-16",
            {
                "signal_units": count,
                "timing": "window",
                "time_window_s": duration,
            },
        )


def read(
    iq, rate, mode, *, centre=1624500000, norad=None, output=None, use_picture_environment=True
):
    from airsweeper import listen_itl

    if mode == listen_aero.MODE:
        yield from _aero(iq, rate)
        return
    with TemporaryDirectory() as tmp:
        work = Path(tmp)
        source = work / "input.c64"
        simplex = mode == "iridium" and centre >= 1626000000
        if simplex:
            iq = listen_itl.baseband(iq, rate)
            rate = 1000000
            centre -= 100000
        elif mode == "iridium" and rate % 500000:
            from math import gcd

            factor = gcd(rate, 1000000)
            iq = resample_poly(iq, 1000000 // factor, rate // factor)
            rate = 1000000
        iq.astype("<c8", copy=False).tofile(source)
        if mode == "iridium":
            bursts = _run(
                [
                    "iridium-extractor",
                    "--offline",
                    *(["-b", "16", "-w", "38000", "-d", "9"] if simplex else []),
                    "-f",
                    "cf32_le",
                    "-r",
                    str(rate),
                    "-c",
                    str(centre),
                    str(source),
                ],
                work,
            )
            parser = decoder_programs.find(
                "iridium-parser.py", readable_script=True
            ) or decoder_programs.configured_target("iridium-parser.py")
            if simplex:
                yield from listen_itl.frames(bursts, parser, work, _parse)
                return
            for variant, kind in (("IBC", "IridiumBCMessage"), ("IRA", "IridiumRAMessage")):
                rows = _parse([parser, "-e", "-p", "--filter", kind, "-o", "json"], work, bursts)
                for item in _iridium_rows(rows):
                    stamp = item.get("timestamp")
                    if (
                        item.get("type") != kind
                        or type(stamp) not in (int, float)
                        or not 0 <= stamp <= len(iq) / rate * 1000
                    ):
                        continue
                    fields = _iridium_fields(item, variant)
                    if fields is None or (
                        variant == "IBC" and not {"sv_id", "beam_id"} <= fields.keys()
                    ):
                        continue
                    check = f"{variant} BCH and parity"
                    if variant == "IRA":
                        fields.update(certainty="measured", wire_check=check)
                        check = None
                    yield stamp / 1000, check, dict(fields, type=mode, variant=variant)
            return
        if mode == "sat-telemetry":
            number = str(norad) if norad is not None else os.environ.get("SATELLITE_NORAD", "")
            if not number.isdecimal():
                raise ReaderError("select a SatYAML transmitter with SATELLITE_NORAD")
            # KISS strips the checksum and mixes transmitters. Only attribute frames
            # when every transmitter in this definition has the same checked framing.
            profile = json.loads(
                _run(
                    [
                        os.environ.get("SATELLITES_PYTHON", "/usr/bin/python3"),
                        "-I",
                        "-c",
                        (
                            "import sys,json; from satellites.satyaml import yamlfiles; "
                            "y=yamlfiles.open_satyaml(norad=int(sys.argv[1])); "
                            "print(json.dumps([[x['framing'],x['baudrate']] for x in y['transmitters'].values()]))"
                        ),
                        number,
                    ],
                    work,
                )
            )
            target = work / "result.kiss"
            args = [
                "gr_satellites",
                number,
                "--rawfile",
                str(source),
                "--iq",
                "--samp_rate",
                str(rate),
                "--kiss_out",
                str(target),
            ]
            _run(args, work)
            # Preserve the normal wide-deviation run. A narrow 1200 baud
            # transmitter can be lost to noise in the default 5 kHz filter.
            if (
                {tx[0] for tx in profile} == {"USP"}
                and any(tx[1] == 1200 for tx in profile)
                and not target.stat().st_size
            ):
                _run([*args, "--deviation", "300", "--use_agc"], work)
            for frame in target.read_bytes().split(b"\xc0")[1:-1]:
                if frame[:1] != b"\x00" or len(frame) < 2:
                    continue
                raw = frame[1:].replace(b"\xdb\xdc", b"\xc0").replace(b"\xdb\xdd", b"\xdb")
                check, fields = telemetry(raw, profile)
                yield (
                    0.0,
                    check,
                    dict(fields, norad=int(number), timing="window", time_window_s=len(iq) / rate),
                )
            return
        params = ["--samplerate", str(rate), "--baseband_format", "cf32"]
        if mode in SATELLITE_VARIANTS:
            yield from pictures(
                work,
                source,
                mode,
                params,
                len(iq) / rate,
                output=output,
                use_picture_environment=use_picture_environment,
            )
            return
        if mode == "orbcomm":
            _run(_satdump_pipeline_args("orbcomm_stx", source, work, params), work)
        elif mode == "inmarsat-c":
            _run(
                [
                    "satdump",
                    "module",
                    "psk_demod",
                    str(source),
                    "signal",
                    f"--samplerate={rate}",
                    "--baseband_format=cf32",
                    "--symbolrate=1200",
                    "--rrc_alpha=0.6",
                    "--constellation=bpsk",
                    "--pll_bw=0.03",
                ],
                work,
            )
            _run(
                ["satdump", "module", "inmarsat_stdc_decoder", str(_one(work, ".soft")), "frames"],
                work,
            )
        else:
            raise ValueError("unknown satellite mode")
        for item in signalling(_one(work, ".frm").read_bytes(), mode):
            # One short checksum is not a recording-level noise bound. Keep
            # new variants as measured while retaining their actual wire check.
            measured = item["variant"] not in {"bulletin", "sync", "channel list"}
            if measured:
                item.update(certainty="measured", wire_check="Fletcher-16")
            yield (
                0.0,
                None if measured else "Fletcher-16",
                dict(item, timing="window", time_window_s=len(iq) / rate),
            )


def _iridium_rows(rows):
    for line in rows.splitlines():
        try:
            item = json.loads(line)
        except ValueError, RecursionError:
            raise ReaderError("invalid iridium parser output") from None
        if not isinstance(item, dict) or not isinstance(item.get("type"), str):
            raise ReaderError("invalid iridium parser header")
        if not any(item.get(key) for key in ("error", "encrypted", "protected")):
            yield item


def _iridium_fields(item: dict, variant: str) -> dict | None:
    """Read the public broadcast fields named by iridium-toolkit bitsparser.py."""
    if variant == "IBC":
        return {
            name: item[name]
            for name, upper in (
                ("sv_id", 127),
                ("beam_id", 63),
                ("slot", 1),
                ("iri_time", 2**32 - 1),
                ("sv_blocking", 1),
                ("acqu_subband", 31),
                ("acqu_channels", 7),
            )
            if type(item.get(name)) is int and 0 <= item[name] <= upper
        }
    fields = {}
    for name, target, low, high in (
        ("ra_sat", "sv_id", 0, 127),
        ("ra_cell", "beam_id", 0, 63),
        ("ra_int", "ra_int", 0, 127),
        ("ra_ts", "ra_ts", 0, 1),
        ("ra_bc_sb", "ra_bc_sb", 0, 31),
        ("ra_pos_x", "ra_pos_x", -2048, 2047),
        ("ra_pos_y", "ra_pos_y", -2048, 2047),
        ("ra_pos_z", "ra_pos_z", -2048, 2047),
    ):
        value = item.get(name, item.get(target))
        if type(value) is int and low <= value <= high:
            fields[target] = value
    if not {"ra_int", "ra_ts", "ra_bc_sb"} <= fields.keys():
        return None
    lat, lon = item.get("ra_lat"), item.get("ra_lon")
    if lat is not None or lon is not None:
        if (
            not isinstance(lat, (int, float))
            or isinstance(lat, bool)
            or not isinstance(lon, (int, float))
            or isinstance(lon, bool)
            or not (-90 <= lat <= 90 and -180 <= lon <= 180)
        ):
            return None
        fields["latitude"] = round(float(lat), 5)
        fields["longitude"] = round(float(lon), 5)
    radius = item.get("ra_alt")
    if (
        isinstance(radius, (int, float))
        and not isinstance(radius, bool)
        and 0 < radius <= 4 * 2048 * math.sqrt(3)
    ):
        fields["geocentric_radius_km"] = round(float(radius), 3)
    return fields


def telemetry(raw, profile):
    """Only known checksum-enforcing gr-satellites deframers may emit private bytes."""
    from airsweeper.listen_packet import fields

    kinds = {tx[0] for tx in profile}
    speeds = {tx[1] for tx in profile}
    if kinds == {"GEOSCAN"}:
        return "GEOSCAN CRC16", {"type": "geoscan", "frame_hex": raw.hex(), "octets": len(raw)}
    if kinds == {"USP"} or (kinds and kinds <= {"AX.25", "AX.25 G3RUH"}):
        packet = fields(raw, profile[0][1])
        if packet:
            if len(speeds) > 1:
                packet.pop("speed", None)
            # USP uses the gr-satellites Reed-Solomon decoder before
            # extracting the AX.25 payload. There is no independent FCS here.
            check = "AX.25 FCS"
            if kinds == {"USP"}:
                check = "USP Reed-Solomon"
                packet.update(framing="USP", layout="AX.25 inside a USP frame")
            return check, {k: v for k, v in packet.items() if v is not None}
    return None, {"type": "sat-telemetry", "certainty": "measured", "octets": len(raw)}


def checked_run(path):
    """CCSDS 131.0-B conventional basis, four interleaved RS(255,223) words."""
    import numpy as np

    from airsweeper.detectors.reed_solomon import ReedSolomon

    field = ReedSolomon(0x187, 0)
    powers = np.asarray([*field.exp[:255], 0], dtype=np.uint8)
    logs = np.asarray(field.log)
    roots = 11 * np.arange(112, 144)[:, None, None] * np.arange(254, -1, -1)[None, :, None]
    indices = (roots + logs) % 255
    indices[:, :, 0] = 255
    lookup = powers[indices]
    positions = np.arange(255)
    best = run = 0
    with path.open("rb") as stream:
        while frame := stream.read(1024):
            if (
                len(frame) != 1024
                or not frame.startswith(bytes.fromhex("1acffc1d"))
                or not any(frame[4:896])
            ):
                run = 0
                continue
            words = np.frombuffer(frame, dtype=np.uint8, offset=4).reshape(255, 4).T
            syndromes = np.bitwise_xor.reduce(lookup[:, positions, words], axis=-1)
            run = 0 if syndromes.any() else run + 1
            best = max(best, run)
    return best


def image_size(image):
    from PIL import Image

    try:
        with image.open("rb") as stream:
            stream.seek(-12, os.SEEK_END)
            if stream.read() != bytes.fromhex("0000000049454e44ae426082"):
                return None
        with Image.open(image, formats=("PNG",)) as picture:
            picture.verify()
        with Image.open(image, formats=("PNG",)) as picture:
            picture.load()
            return picture.size
    except OSError, ValueError, SyntaxError, Image.DecompressionBombError:
        return None


def pictures(work, source, mode, params, duration, *, output=None, use_picture_environment=True):
    """Require a run of transfer frames and an actual image from the same private job."""
    import hashlib
    import shutil

    variants = SATELLITE_VARIANTS[mode]
    pipeline = os.getenv("SATDUMP_WEATHER", variants[0])
    if pipeline not in variants:
        raise ReaderError("select a compatible weather pipeline")
    destination = os.getenv("SATDUMP_PICTURES", output) if use_picture_environment else output
    folder = Path(destination) if destination else None
    if (
        folder is None
        or (not use_picture_environment and folder.is_symlink())
        or not folder.is_dir()
        or folder.stat().st_mode & 0o077
    ):
        raise ReaderError("set SATDUMP_PICTURES to a private output directory")
    _run(_satdump_pipeline_args(pipeline, source, work, params), work)
    count = max(
        (checked_run(path) for path in work.glob("*.cadu") if not path.is_symlink()), default=0
    )
    for image in work.rglob("*.png"):
        if image.is_symlink() or not image.is_file():
            continue
        size = image_size(image)
        if not size:
            continue
        if count < MIN_SATELLITE_FRAMES:
            yield (
                0.0,
                None,
                {
                    "type": mode,
                    "variant": pipeline,
                    "certainty": "measured",
                    "frames_in_run": count,
                    "timing": "window",
                    "time_window_s": duration,
                },
            )
            return
        with image.open("rb") as stream:
            name = hashlib.file_digest(stream, "sha256").hexdigest() + ".png"
        with TemporaryDirectory(dir=folder) as staging:
            copy = Path(staging) / name
            shutil.copyfile(image, copy)
            copy.chmod(0o600)
            copy.replace(folder / name)
        yield (
            0.0,
            SATELLITE_CHECK,
            {
                "type": mode,
                "variant": pipeline,
                "image": name,
                "frames_in_run": count,
                "width": size[0],
                "height": size[1],
                "timing": "window",
                "time_window_s": duration,
            },
        )
