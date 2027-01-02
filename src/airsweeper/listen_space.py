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
VERSION = 7
BAND_VERSION = 6  # Standalone Iridium reads the band and expanded IMS/ISY/IRA messages.
MODES = (
    "orbcomm",
    "inmarsat-c",
    *listen_aero.MODES,
    "iridium",
    "sat-telemetry",
    "lrpt",
    "hrpt",
)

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
    if pipeline in listen_aero._PIPELINES.values():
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
    if packet[-2:] == b"\0\0":
        return False
    total = acc = 0
    for byte in packet:
        total += byte
        acc += total
    return (total | acc) & 255 == 0


def _signed20(value):
    return value - (1 << 20) if value & (1 << 19) else value


def _ecef_to_wgs84(x_km, y_km, z_km):
    """WGS-84 latitude, longitude and height from ECEF kilometres."""
    x, y, z = x_km * 1000.0, y_km * 1000.0, z_km * 1000.0
    if not all(math.isfinite(v) for v in (x, y, z)) or (x == y == z == 0):
        return None
    a, f = 6378137.0, 1 / 298.257223563
    e2, b = f * (2 - f), a * (1 - f)
    p = math.hypot(x, y)
    lon = math.degrees(math.atan2(y, x)) if p else 0.0
    if p < 1e-9:
        return (math.copysign(90.0, z) if z else 0.0), lon, (abs(z) - b) / 1000.0
    lat = math.atan2(z, p * (1 - e2))
    for _ in range(12):
        sin_lat = math.sin(lat)
        radius = a / math.sqrt(1 - e2 * sin_lat * sin_lat)
        cos_lat = math.cos(lat)
        height = p / cos_lat - radius if abs(cos_lat) > 1e-12 else abs(z) - radius * (1 - e2)
        updated = math.atan2(z, p * (1 - e2 * radius / (radius + height)))
        if abs(updated - lat) < 1e-13:
            lat = updated
            break
        lat = updated
    sin_lat = math.sin(lat)
    radius = a / math.sqrt(1 - e2 * sin_lat * sin_lat)
    cos_lat = math.cos(lat)
    height = p / cos_lat - radius if abs(cos_lat) > 1e-12 else abs(z) - radius * (1 - e2)
    lat_deg, lon_deg = math.degrees(lat), lon
    if not (-90 <= lat_deg <= 90 and math.isfinite(height)):
        return None
    if lon_deg > 180:
        lon_deg -= 360
    elif lon_deg < -180:
        lon_deg += 360
    return lat_deg, lon_deg, height / 1000.0


def _orbcomm_frequency(value, base=137_000_000):
    return base + int(value) * 2500


def _orbcomm_ephemeris(packet):
    """Decode the 24-byte satellite ephemeris frame used by OrbcommPlotter."""
    reversed_packet = packet[:2] + packet[2:22][::-1] + packet[22:]
    satellite = reversed_packet[1]
    week = int.from_bytes(reversed_packet[2:4], "big")
    time_of_week = int.from_bytes(reversed_packet[4:7], "big")
    bits = "".join(f"{byte:08b}" for byte in reversed_packet[7:22])
    values = [int(bits[index : index + 20], 2) for index in range(0, 120, 20)]
    x_raw, y_raw, z_raw = values[5], values[4], values[3]
    vx_raw, vy_raw, vz_raw = values[2], values[1], values[0]
    max_radius = 8378155.0
    max_velocity = 7700.0
    scale = float(1 << 20)
    x_km = ((2.0 * x_raw * max_radius) / scale - max_radius) / 1000.0
    y_km = ((2.0 * y_raw * max_radius) / scale - max_radius) / 1000.0
    z_km = ((2.0 * z_raw * max_radius) / scale - max_radius) / 1000.0
    fields = {
        "type": "orbcomm",
        "variant": "ephemeris",
        "frame_hex": packet.hex(),
        "satellite": satellite,
        "week": week,
        "week_number": week,
        "time_of_week": time_of_week,
        "x_km": round(x_km, 3),
        "y_km": round(y_km, 3),
        "z_km": round(z_km, 3),
        "vx_km_s": round(((2.0 * vx_raw * max_velocity) / scale - max_velocity) / 1000.0, 6),
        "vy_km_s": round(((2.0 * vy_raw * max_velocity) / scale - max_velocity) / 1000.0, 6),
        "vz_km_s": round(((2.0 * vz_raw * max_velocity) / scale - max_velocity) / 1000.0, 6),
    }
    position = _ecef_to_wgs84(x_km, y_km, z_km)
    if position is not None:
        lat, lon, height = position
        fields.update(
            latitude=round(lat, 5),
            longitude=round(lon, 5),
            height_km=round(height, 3),
        )
    return fields


def _orbcomm_ephemeris_short(packet):
    value = int.from_bytes(packet[1:10], "little")
    x_km = _signed20(value & 0xFFFFF) / 64.0
    y_km = _signed20((value >> 20) & 0xFFFFF) / 64.0
    z_km = _signed20((value >> 40) & 0xFFFFF) / 64.0
    fields = {
        "type": "orbcomm",
        "variant": "ephemeris",
        "frame_hex": packet.hex(),
        "x_km": x_km,
        "y_km": y_km,
        "z_km": z_km,
        "seconds": (value >> 60) & 0xFFF,
    }
    position = _ecef_to_wgs84(x_km, y_km, z_km)
    if position is not None:
        lat, lon, height = position
        fields.update(
            latitude=round(lat, 5),
            longitude=round(lon, 5),
            height_km=round(height, 3),
        )
    return fields


def _orbcomm_packet(packet):
    kind = packet[0]
    fields = {"type": "orbcomm", "frame_hex": packet.hex()}
    if kind == 0x65:
        channel_value = packet[5]
        slot = channel_value + 256 if channel_value <= 64 else channel_value
        fields.update(
            variant="sync",
            satellite=packet[3],
            gateway=packet[3],
            channel_hz=_orbcomm_frequency(slot),
            channel_mhz=round(_orbcomm_frequency(slot) / 1e6, 4),
        )
        if len(packet) >= 7:
            fields["frame_counter"] = packet[6] >> 4
    elif kind == 0x1A:
        fields.update(
            variant="message",
            message_id=packet[1],
            part=packet[2] & 0x7F,
            last=bool(packet[2] & 0x80),
            text="".join(chr(c) if 0x20 <= c < 0x7F else " " for c in packet[3:10]).rstrip(),
        )
    elif kind in (0x1B, 0x1C):
        # Channel list packets hold five 12-bit channel values in bytes 2..9.
        raw = int.from_bytes(packet[2:10], "little")
        channels = [(raw >> shift) & 4095 for shift in range(48, -1, -12)]
        fields.update(
            variant="channel list" if kind == 0x1C else "uplink",
            list_index=packet[1] & 15,
            channels=channels,
        )
        if kind == 0x1B:
            fields["channels_mhz"] = [
                round(137.0 + value * 0.0025, 4) for value in channels if value
            ]
    elif kind == 0x1D:
        fields.update(
            variant="network",
            gateway=packet[1],
            status=packet[2] if len(packet) > 2 else 0,
            status_hex=f"{packet[2]:02X}" if len(packet) > 2 else "00",
            data_hex=packet[1:-2].hex(),
        )
    elif kind == 0x1E:
        fields.update(variant="fill", data_hex=packet[1:-2].hex())
    elif kind == 0x1F:
        if len(packet) >= 24:
            return _orbcomm_ephemeris(packet)
        return _orbcomm_ephemeris_short(packet)
    elif kind == 0x22:
        fields.update(
            variant="elements",
            satellite=packet[1],
            inclination=int.from_bytes(packet[2:4], "little") / 100.0,
            raan=int.from_bytes(packet[4:6], "little") / 100.0,
            arg_latitude=int.from_bytes(packet[6:8], "little") / 100.0,
            period_min=int.from_bytes(packet[8:10], "little") / 100.0,
        )
    else:
        return None
    return fields


def signalling(data, mode, *, certainty: str = "measured"):
    """Decode checked ORBCOMM STX packets and Inmarsat-C STD-C frames."""
    if mode == "inmarsat-c":
        from airsweeper.listen_inmarsat import StdcParser

        parser = StdcParser(certainty)
        for start in range(0, len(data) - 640 + 1, 640):
            yield from parser.parse_frame(data[start : start + 640])
        yield from parser.flush()
        return
    for start in range(0, len(data) - 600 + 1, 600):
        frame = data[start : start + 600]
        at = 0
        while at < len(frame):
            kind = frame[at]
            if not kind:
                at += 12
                continue
            if at + 12 > len(frame):
                break
            short = frame[at : at + 12]
            long = frame[at : at + 24] if at + 24 <= len(frame) else None
            if kind in (0x65, 0x1F):
                # A checked 12-byte packet ends at the frame's packet boundary. Two
                # adjacent checked packets also satisfy the 24-byte Fletcher sum, so
                # prefer the short packet before treating the bytes as a long one.
                if _checked(short):
                    packet, at = short, at + 12
                elif long is not None and _checked(long):
                    packet, at = long, at + 24
                else:
                    at += 24 if long is not None and kind == 0x65 else 12
                    continue
            elif _checked(short):
                packet, at = short, at + 12
            elif long is not None and _checked(long):
                packet, at = long, at + 24
            else:
                at += 12
                continue
            if fields := _orbcomm_packet(packet):
                yield fields


def _one(work, suffix):
    paths = list(work.glob("*" + suffix))
    if len(paths) != 1:
        raise ReaderError("expected one satellite output")
    return paths[0]


def _aero(iq, rate, mode=listen_aero.MODE):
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
        _run(
            _satdump_pipeline_args(listen_aero.mode_pipeline(mode), source, work, ()),
            work,
        )
        rows = [
            dict(fields, timing="window", time_window_s=duration)
            for fields in listen_aero.parse_output(work, mode=mode)
        ]
    for fields in rows:
        yield 0.0, "Aero signal unit CRC-16", fields


def _satdump_inmarsat(iq, rate, context=None):
    with TemporaryDirectory() as tmp:
        work = Path(tmp)
        source = work / "input.c64"
        iq.astype("<c8", copy=False).tofile(source)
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
        data = _one(work, ".frm").read_bytes()
        from airsweeper.listen_inmarsat import _certainty as inmarsat_certainty

        certainty = inmarsat_certainty(context, len(iq) / rate)
        for item in signalling(data, "inmarsat-c", certainty=certainty):
            yield (
                0.0,
                "Fletcher-16",
                dict(
                    item,
                    timing="window",
                    time_window_s=len(iq) / rate,
                ),
            )


def _inmarsat(iq, rate, context=None):
    from contextlib import closing

    from airsweeper import listen_inmarsat

    error = None
    if decoder_programs.find("satdump"):
        with closing(_satdump_inmarsat(iq, rate, context)) as rows:
            try:
                first = next(rows, None)
            except ReaderError as exc:
                error = exc
            else:
                if first is not None:
                    yield first
                    yield from rows
                    return
    rows = listen_inmarsat.read(iq, rate, context=context)
    if (first := next(rows, None)) is not None:
        yield first
        yield from rows
    elif error is not None:
        raise error


def read(
    iq,
    rate,
    mode,
    *,
    centre=1624500000,
    band_width=None,
    norad=None,
    output=None,
    use_picture_environment=True,
    context=None,
):
    if mode == "iridium":
        yield from _iridium(iq, rate, centre, band_width)
        return
    if mode in listen_aero.MODES:
        yield from _aero(iq, rate, mode)
        return
    if mode == "inmarsat-c":
        yield from _inmarsat(iq, rate, context)
        return
    with TemporaryDirectory() as tmp:
        work = Path(tmp)
        source = work / "input.c64"
        iq.astype("<c8", copy=False).tofile(source)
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
        else:
            raise ValueError("unknown satellite mode")
        for item in signalling(_one(work, ".frm").read_bytes(), mode):
            yield 0.0, "Fletcher-16", dict(item, timing="window", time_window_s=len(iq) / rate)


_IRIDIUM_BROADCASTS = (
    ("IBC", "IridiumBCMessage"),
    ("IRA", "IridiumRAMessage"),
    ("IMS", "IridiumMSMessage"),
    ("ISY", "IridiumSYMessage"),
)
_IRIDIUM_TYPES = {
    "IBC": {"IridiumBCMessage"},
    "IRA": {"IridiumRAMessage"},
    "IMS": {
        "IridiumMSMessage",
        "IridiumMSMessageBody",
        "IridiumMessagingAscii",
        "IridiumMessagingBCD",
        "IridiumMSGMessage",
    },
    "ISY": {"IridiumSYMessage"},
    "ITL": {"IridiumSTLMessage"},
}
_IRIDIUM_TIME = (("ITL", "IridiumSTLMessage"),)


_RESAMPLE_OUT = 1 << 20


def _write_resampled(iq, up, down, source, *, shift_period=None):
    """Write a rational resample in bounded chunks, optionally shifting by 1/period cycles."""
    import numpy as np

    common = math.gcd(up, down)
    up //= common
    down //= common
    if up == down == 1 and shift_period is None:
        iq.astype("<c8", copy=False).tofile(source)
        return
    pattern = None
    if shift_period is not None:
        pattern = np.exp(2j * np.pi * np.arange(shift_period) / shift_period).astype("c8")

    def shifted(segment, offset):
        if pattern is None:
            return segment
        first = offset % shift_period
        count = first + segment.size
        phase = np.resize(pattern, (count + shift_period - 1) // shift_period * shift_period)
        return segment * phase[first : first + segment.size]

    n = len(iq)
    if n == 0:
        source.write_bytes(b"")
        return
    if up == down == 1:
        with source.open("wb") as out:
            for start in range(0, n, _RESAMPLE_OUT):
                segment = iq[start : start + _RESAMPLE_OUT]
                shifted(segment, start).astype("<c8", copy=False).tofile(out)
        return
    half_len = 10 * max(up, down)
    radius = (half_len + down + up - 1) // up + 1
    overlap_in = (radius + down - 1) // down * down
    block_down = max(1, _RESAMPLE_OUT // max(up, down))
    block_in = block_down * down
    total = (n * up + down - 1) // down
    with source.open("wb") as out:
        start = 0
        while start < n:
            first = max(0, start - overlap_in)
            last = min(n, start + block_in + overlap_in)
            segment = resample_poly(iq[first:last], up, down)
            origin = first * up // down
            wanted = start * up // down
            local = wanted - origin
            stop = min(total, (start + block_in) * up // down)
            take = stop - wanted
            if take <= 0:
                break
            part = segment[local : local + take]
            if part.size < take:
                part = np.pad(part, (0, take - part.size))
            shifted(part, wanted).astype("<c8", copy=False).tofile(out)
            start += block_in


def _iridium(iq, rate, centre, width):
    duration = len(iq) / rate
    if not duration:
        return
    simplex = centre >= 1626000000 and (width is None or rate <= 1000000)
    tune = centre
    shift_period = None
    if simplex:
        # Retain the sensitive, shifted simplex profile on narrow recordings.
        # A full 1 MS/s input needs more room for the 100 kHz move.
        target = 1500000 if width is not None and rate > 800000 else 1000000
        shift_period = target // 100000
        tune -= 100000
    else:
        # gr-iridium a09b254 needs both a 100 kHz and a 250 kHz multiple.
        # Round up for a band read so that the original edges are not cropped.
        target = (rate + 499999) // 500000 * 500000 if width is not None else 1000000
        if rate % 500000 == 0:
            target = rate
    with TemporaryDirectory() as tmp:
        work = Path(tmp)
        source = work / "input.c64"
        common = math.gcd(rate, target)
        _write_resampled(iq, target // common, rate // common, source, shift_period=shift_period)
        rate = target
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
                str(tune),
                str(source),
            ],
            work,
        )
        if not bursts:
            return
        parser = decoder_programs.find(
            "iridium-parser.py", readable_script=True
        ) or decoder_programs.configured_target("iridium-parser.py")
        variants = (
            _IRIDIUM_BROADCASTS + _IRIDIUM_TIME
            if width is not None
            else _IRIDIUM_TIME
            if simplex
            else _IRIDIUM_BROADCASTS
        )
        band = (centre, width) if width is not None else None
        reports = _iridium_reports(bursts, parser, work, variants, duration, band)
        if band is None:
            yield from reports
        else:
            # One run per band; also collapse exact repeats from the tool without
            # treating two co-timed bursts on different carriers as the same frame.
            rows = {
                (delay, fields["burst_frequency_hz"], json.dumps(fields, sort_keys=True)): (
                    delay,
                    check,
                    fields,
                )
                for delay, check, fields in reports
            }
            yield from (rows[key] for key in sorted(rows))


def _iridium_reports(bursts, parser, work, variants, duration, band):
    from airsweeper import listen_itl

    for variant, kind in variants:
        data = b"".join(listen_itl.candidates(bursts)) if variant == "ITL" else bursts
        if not data:
            continue
        if variant == "IMS":
            try:
                rows = _parse([parser, "-e", "--filter", kind, "-o", "json"], work, data)
                items = list(_iridium_rows(rows))
            except ReaderError, AssertionError:
                items = []
            if not items:
                try:
                    rows = _parse(
                        [parser, "-e", "--filter", "IridiumMSGMessage", "-o", "json"], work, data
                    )
                    items = list(_iridium_rows(rows))
                except ReaderError, AssertionError:
                    items = []
        else:
            rows = _parse([parser, "-e", "--filter", kind, "-o", "json"], work, data)
            items = list(_iridium_rows(rows))
        for item in items:
            stamp = item.get("timestamp")
            hz = item.get("frequency")
            fixederrs = item.get("fixederrs", 0)
            if (
                item["type"] not in _IRIDIUM_TYPES[variant]
                or type(stamp) not in (float, int)
                or not 0 <= stamp < duration * 1000
                or item.get("uplink", 0) != 0
                or type(fixederrs) is not int
                or fixederrs < 0
                or (band and (type(hz) is not int or 2 * abs(hz - band[0]) >= band[1]))
            ):
                continue
            fields = listen_itl.fields(item) if variant == "ITL" else _iridium_fields(item, variant)
            if fields is None or (variant == "IBC" and not {"sv_id", "beam_id"} <= fields.keys()):
                continue
            check = (
                "ITL access, header and PRS" if variant == "ITL" else f"{variant} BCH and parity"
            )
            if band:
                fields["burst_frequency_hz"] = hz
            yield stamp / 1000, check, dict(fields, type="iridium", variant=variant)


def _iridium_rows(rows):
    for line in rows.splitlines():
        try:
            item = json.loads(line)
        except ValueError, RecursionError:
            raise ReaderError("invalid iridium parser output") from None
        if not isinstance(item, dict) or not isinstance(item.get("type"), str):
            raise ReaderError("invalid iridium parser header")
        if not any(item.get(key) for key in ("error", "parse_error", "encrypted", "protected")):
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
    if variant == "IMS":
        if item.get("pkt_csum_ok") is False:
            return None
        fields = {}
        for name, low, high in (
            ("block", 0, 15),
            ("frame", 0, 63),
            ("bch_blocks", 0, 31),
            ("msg_trailer", 0, 2),
            ("fill", 0, 255),
            ("msg_ric", 0, 2**22 - 1),
            ("msg_format", 0, 7),
            ("msg_seq", 0, 63),
            ("msg_len", 0, 2047),
            ("msg_ctr", 0, 2047),
            ("msg_ctr_max", 0, 2047),
            ("msg_checksum", 0, 127),
            ("pkt_csum", 0, 1023),
        ):
            value = item.get(name)
            if type(value) is int and low <= value <= high:
                fields[name] = value
        group = item.get("group")
        if (isinstance(group, str) and group == "A") or (type(group) is int and 0 <= group <= 3):
            fields["group"] = group
        if "msg_ric" in fields:
            fields["ric"] = fields["msg_ric"]
        for key in ("msg_ascii", "text"):
            value = item.get(key)
            if isinstance(value, str):
                fields["text"] = value.removesuffix("[3]").rstrip()
                break
        bcd = item.get("bcd")
        if isinstance(bcd, str) and bcd and all(c in "0123456789abcdefABCDEF" for c in bcd):
            fields["bcd"] = bcd
        return fields or None
    if variant == "ISY":
        fields = {}
        for name, low, high in (
            ("ft", 0, 7),
            ("lcw_ft", 0, 3),
            ("lcw_code", 0, 15),
            ("sv_id", 0, 127),
            ("beam_id", 0, 63),
            ("slot", 0, 1),
        ):
            value = item.get(name)
            if type(value) is int and low <= value <= high:
                fields[name] = value
        sync = item.get("sync")
        if isinstance(sync, list) and all(type(v) is int and 0 <= v <= 255 for v in sync):
            fields["sync"] = sync
        for name in ("lcw2", "lcw3"):
            value = item.get(name)
            if isinstance(value, str) and value and set(value) <= {"0", "1"} and len(value) <= 64:
                fields[name] = value
        return fields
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
    fields = {"type": "sat-telemetry", "certainty": "measured", "octets": len(raw)}
    if kinds and kinds.isdisjoint({"GEOSCAN", "USP", "AX.25", "AX.25 G3RUH"}):
        fields["frame_hex"] = raw.hex()
    return None, fields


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
    requested = os.getenv("SATDUMP_WEATHER")
    if requested is not None:
        if requested not in variants:
            raise ReaderError("select a compatible weather pipeline")
        pipelines = (requested,)
    else:
        pipelines = variants
    destination = os.getenv("SATDUMP_PICTURES", output) if use_picture_environment else output
    folder = Path(destination) if destination else None
    if (
        folder is None
        or (not use_picture_environment and folder.is_symlink())
        or not folder.is_dir()
        or folder.stat().st_mode & 0o077
    ):
        raise ReaderError("set SATDUMP_PICTURES to a private output directory")

    def store(image):
        with image.open("rb") as stream:
            name = hashlib.file_digest(stream, "sha256").hexdigest() + ".png"
        with TemporaryDirectory(dir=folder) as staging:
            copy = Path(staging) / name
            shutil.copyfile(image, copy)
            copy.chmod(0o600)
            copy.replace(folder / name)
        return name

    errors = []
    measured = []
    seen_images = set()
    for index, pipeline in enumerate(pipelines):
        run_work = work if len(pipelines) == 1 else work / f"variant-{index}"
        run_work.mkdir(mode=0o700, exist_ok=True)
        try:
            _run(_satdump_pipeline_args(pipeline, source, run_work, params), run_work)
        except ReaderError as exc:
            errors.append(exc)
            continue
        count = max(
            (checked_run(path) for path in run_work.glob("*.cadu") if not path.is_symlink()),
            default=0,
        )
        images = []
        for image in run_work.rglob("*.png"):
            if image.is_symlink() or not image.is_file():
                continue
            size = image_size(image)
            if size:
                images.append((image, size))
        if not images:
            continue
        if count >= MIN_SATELLITE_FRAMES:
            for image, size in images:
                name = store(image)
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
            return
        for image, size in images:
            name = store(image)
            if name in seen_images:
                continue
            seen_images.add(name)
            measured.append(
                {
                    "type": mode,
                    "variant": pipeline,
                    "image": name,
                    "certainty": "measured",
                    "frames_in_run": count,
                    "width": size[0],
                    "height": size[1],
                    "timing": "window",
                    "time_window_s": duration,
                }
            )
    if measured:
        for row in measured:
            yield 0.0, None, row
        return
    if errors:
        raise errors[0]
