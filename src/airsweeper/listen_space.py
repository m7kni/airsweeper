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
VERSION = 4
BAND_VERSION = 5  # Standalone Iridium now reads the available band, not a tuned cut.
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


def signalling(data, mode):
    """ORBCOMM STX system packets and Inmarsat-C bulletin boards only."""
    size = 600 if mode == "orbcomm" else 640
    for start in range(0, len(data) - size + 1, size):
        frame = data[start : start + size]
        if mode == "orbcomm":
            at = 0
            while at < len(frame):
                kind = frame[at]
                length = 24 if kind == 0x65 else 12
                packet = frame[at : at + length]
                if kind in (0x65, 0x1C) and len(packet) == length and _checked(packet):
                    fields = {
                        "type": mode,
                        "variant": "sync" if kind == 0x65 else "channel list",
                        "frame_hex": packet.hex(),
                    }
                    if kind == 0x65:
                        slot = packet[5]
                        fields["channel_hz"] = 137000000 + 2500 * (
                            slot + 256 if slot <= 64 else slot
                        )
                    else:
                        fields["list_index"] = packet[1] & 15
                        fields["channels"] = [
                            (int.from_bytes(packet[2:10], "little") >> shift) & 4095
                            for shift in range(48, -1, -12)
                        ]
                    yield fields
                at += length
        else:
            n = (frame[0] & 15) + 1
            packet = frame[:n]
            number = int.from_bytes(packet[2:4], "big")
            if (
                frame[0] >> 4 == 7
                and n >= 14
                and packet[-2:] != bytes(2)
                and _checked(packet)
                and number < 10000
            ):
                yield {
                    "type": mode,
                    "variant": "bulletin",
                    "network_version": packet[1],
                    "frame": number,
                    "signalling_channels": packet[4] >> 2,
                    "satellite": packet[7] >> 6,
                    "station": packet[7] & 63,
                    "services": int.from_bytes(packet[9:11], "big"),
                    "frame_hex": packet.hex(),
                }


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


def _satdump_inmarsat(iq, rate):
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
        with _one(work, ".frm").open("rb") as source_file:
            for frame in iter(lambda: source_file.read(640), b""):
                for item in signalling(frame, "inmarsat-c"):
                    yield (
                        0.0,
                        "Fletcher-16",
                        dict(item, timing="window", time_window_s=len(iq) / rate),
                    )


def _inmarsat(iq, rate):
    from contextlib import closing

    from airsweeper import listen_inmarsat

    error = None
    if decoder_programs.find("satdump"):
        with closing(_satdump_inmarsat(iq, rate)) as rows:
            try:
                first = next(rows, None)
            except ReaderError as exc:
                error = exc
            else:
                if first is not None:
                    yield first
                    yield from rows
                    return
    rows = listen_inmarsat.read(iq, rate)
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
):
    if mode == "iridium":
        yield from _iridium(iq, rate, centre, band_width)
        return
    if mode == listen_aero.MODE:
        yield from _aero(iq, rate)
        return
    if mode == "inmarsat-c":
        yield from _inmarsat(iq, rate)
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


_IRIDIUM_BROADCASTS = (("IBC", "IridiumBCMessage"), ("IRA", "IridiumRAMessage"))
_IRIDIUM_TIME = (("ITL", "IridiumSTLMessage"),)


def _iridium(iq, rate, centre, width):
    from math import gcd

    from airsweeper import listen_itl

    duration = len(iq) / rate
    if not duration:
        return
    simplex = centre >= 1626000000 and (width is None or rate <= 1000000)
    tune = centre
    if simplex:
        # Retain the sensitive, shifted simplex profile on narrow recordings.
        # A full 1 MS/s input needs more room for the 100 kHz move.
        target = 1500000 if width is not None and rate > 800000 else 1000000
        iq = listen_itl.baseband(iq, rate, target)
        rate = target
        tune -= 100000
    else:
        # gr-iridium a09b254 needs both a 100 kHz and a 250 kHz multiple.
        # Round up for a band read so that the original edges are not cropped.
        target = (rate + 499999) // 500000 * 500000 if width is not None else 1000000
        if rate % 500000:
            factor = gcd(rate, target)
            iq = resample_poly(iq, target // factor, rate // factor)
            rate = target
    with TemporaryDirectory() as tmp:
        work = Path(tmp)
        source = work / "input.c64"
        iq.astype("<c8", copy=False).tofile(source)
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
        rows = _parse([parser, "-e", "-p", "--filter", kind, "-o", "json"], work, data)
        for item in _iridium_rows(rows):
            stamp = item.get("timestamp")
            hz = item.get("frequency")
            if (
                item["type"] != kind
                or type(stamp) not in (float, int)
                or not 0 <= stamp < duration * 1000
                or item.get("uplink", 0) != 0
                or item.get("fixederrs", 0) != 0
                or (band and (type(hz) is not int or 2 * abs(hz - band[0]) >= band[1]))
            ):
                continue
            fields = listen_itl.fields(item) if variant == "ITL" else _iridium_fields(item, variant)
            if fields is None or (variant == "IBC" and not {"sv_id", "beam_id"} <= fields.keys()):
                continue
            check = (
                "ITL access, header and PRS" if variant == "ITL" else f"{variant} BCH and parity"
            )
            if variant == "IRA":
                fields.update(certainty="measured", wire_check=check)
                check = None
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
