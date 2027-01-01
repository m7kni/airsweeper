"""Offline open signalling. Keep external tools separate and discard their logs."""

import json
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

from airsweeper import decoder_programs, diagnostics
from airsweeper.listen_readers import ReaderError

NAME = "listen_space_sniffers"
VERSION = 1
# alphafox02 options.c and satellites.c. Neither CLI publishes versioned tags.
# Check the actual interface before handing it a file: --feed on the wrong
# executable can mean a network connection instead of JSON on stdout.
SNIFFERS = ("iridium-sniffer", "inmarsat-sniffer")
_STDC = {1537700000: "4F3", 1541450000: "3F5", 1537100000: "AF1"}


def _run(args, work):
    probe = args[1] == "--help"
    try:
        if probe:
            done = diagnostics.run_program(
                args,
                cwd=work,
                env=diagnostics.decoder_env(HOME=str(work)),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=5,
                check=True,
            )
        else:
            from airsweeper.listen.decoder import capture

            done = capture(args, cwd=work, timeout=150)
    except FileNotFoundError:
        raise ReaderError(f"{args[0]} not installed") from None
    except subprocess.CalledProcessError as exc:
        raise ReaderError(f"{args[0]} exited with status {exc.returncode}") from None
    except OSError, subprocess.SubprocessError:
        raise ReaderError(f"{args[0]} failed") from None
    if probe:
        return done.stdout + done.stderr
    if args[0] == "inmarsat-sniffer" and not (
        b"Active channels: 1 " in done.stderr and b"STD-C EGC decoder: active" in done.stderr
    ):
        raise ReaderError("inmarsat-sniffer did not start the STD-C channel")
    return done.stdout


def check_sniffer(tool):
    """Check the optional file interface without opening a recording or radio."""
    if tool not in SNIFFERS:
        raise ReaderError("unknown satellite sniffer")
    if not decoder_programs.find(tool):
        raise ReaderError(f"{tool} not installed")
    with TemporaryDirectory() as tmp:
        help_text = _run([tool, "--help"], Path(tmp))
    required = [f"Usage: {tool} ".encode(), b"--file", b"--format", b"cf32", b"--sample-rate"]
    if tool == "iridium-sniffer":
        required.extend([b"--center-freq", b"RAW"])
    else:
        required.extend([b"--mode", b"stdc", b"--satellite", b"--feed", b"JSON lines to stdout"])
    if not all(token in help_text for token in required):
        raise ReaderError(f"incompatible {tool} file interface")


def _sniff(tool, source, work, rate, centre):
    check_sniffer(tool)
    args = [tool, "-f", str(source), "--format=cf32", "-r", str(rate), "-c", str(centre)]
    if tool == "inmarsat-sniffer":
        if centre not in _STDC:
            raise ReaderError("inmarsat-sniffer needs a supported STD-C channel centre")
        args.extend(["--mode=stdc", f"--satellite={_STDC[centre]}", "--feed"])
    output = _run(args, work)
    if tool == "iridium-sniffer" and any(
        not row.startswith(b"RAW: ") for row in output.splitlines()
    ):
        raise ReaderError("incompatible iridium-sniffer output")
    return output


def _headers(rows, tool):
    for row in rows.splitlines():
        try:
            item = json.loads(row)
        except ValueError, RecursionError:
            raise ReaderError(f"invalid {tool} output") from None
        if not isinstance(item, dict) or not isinstance(item.get("type"), str):
            raise ReaderError(f"invalid {tool} header")
        yield item


def _safetynet(rows, duration):
    # stdc_decode.c accepts packets with an absent (zero) checksum and feed.c
    # does not expose that distinction. Never claim a checked message.
    from airsweeper.listen_inmarsat import _EGC_SERVICES

    for item in _headers(rows, "inmarsat-sniffer"):
        if item.get("source") != "inmarsat-sniffer":
            raise ReaderError("incompatible inmarsat-sniffer output")
        service, priority = item.get("service"), item.get("priority")
        descriptor = item.get("descriptor")
        if (
            item["type"] == "egc"
            and descriptor in ("0xB0", "0xB1", "0xB2")
            and type(service) is int
            and service in _EGC_SERVICES
            and type(priority) is int
            and 0 <= priority <= 3
        ):
            name, variant = _EGC_SERVICES[service]
            fields = {
                "type": "inmarsat-c",
                "variant": variant,
                "descriptor": descriptor,
                "service": service,
                "service_name": name,
                "priority": priority,
                "timing": "window",
                "time_window_s": duration,
                "certainty": "measured",
            }
            for key, low, high in (
                ("sat_id", 0, 3),
                ("les_id", 0, 63),
                ("channel", 0, 255),
                ("mes_id", 0, 2**24 - 1),
                ("repetition", 0, 31),
                ("message_id", 0, 65535),
                ("packet_no", 0, 255),
            ):
                value = item.get(key)
                if type(value) is int and low <= value <= high:
                    fields[key] = value
                    if key == "message_id":
                        fields["sequence"] = value
                    elif key == "packet_no":
                        fields["packet_number"] = value
            for key, target in (
                ("sat_name", "satellite_name"),
                ("les_name", "les_name"),
                ("text", "text"),
            ):
                value = item.get(key)
                if isinstance(value, str) and value:
                    fields[target] = value
            for key, target in (("uplink_mhz", "uplink_mhz"), ("downlink_mhz", "downlink_mhz")):
                value = item.get(key)
                if isinstance(value, (int, float)) and not isinstance(value, bool):
                    fields[target] = value
            lat, lon = item.get("lat"), item.get("lon")
            if (
                isinstance(lat, (int, float))
                and isinstance(lon, (int, float))
                and not isinstance(lat, bool)
                and not isinstance(lon, bool)
                and -90 <= lat <= 90
                and -180 <= lon <= 180
            ):
                fields["latitude"] = lat
                fields["longitude"] = lon
            yield 0.0, None, fields


def _broadcasts(parser, bursts, work, duration):
    from airsweeper.listen_space import _iridium_fields, _iridium_rows, _parse

    for variant, kind in (("IBC", "IridiumBCMessage"), ("IRA", "IridiumRAMessage")):
        rows = _parse([parser, "-e", "-p", "--filter", kind, "-o", "json"], work, bursts)
        for item in _iridium_rows(rows):
            if item["type"] != kind or (variant == "IBC" and "slot" not in item):
                continue
            timestamp = item.get("timestamp")
            if type(timestamp) not in (float, int) or not 0 <= timestamp < (duration + 1) * 1000:
                raise ReaderError("invalid iridium-sniffer parser fields")
            fields = _iridium_fields(item, variant)
            if fields is None or (variant == "IBC" and "slot" not in fields):
                continue
            # frame_output.c rounds the first burst down to whole seconds to
            # establish its clock. It does not give the offset of sample zero.
            yield (
                0.0,
                f"{variant} BCH and parity",
                dict(
                    fields,
                    type="iridium",
                    variant=variant,
                    timing="window",
                    time_window_s=duration,
                    burst_clock_ms=timestamp,
                ),
            )


def read(iq, rate, mode, *, centre):
    """Use the explicit listen channel, never a harvest reader selection."""
    if not len(iq) or mode not in ("iridium", "inmarsat-c"):
        raise ReaderError("expected a tuned satellite channel")
    if mode == "iridium" and (centre != 1624500000 or rate != 1000000):
        raise ReaderError("iridium-sniffer needs the broadcast channel at 1 MS/s")
    if mode == "inmarsat-c" and rate != 12000:
        raise ReaderError("inmarsat-sniffer needs a 12 kS/s channel")
    with TemporaryDirectory() as tmp:
        work = Path(tmp)
        source = work / "input.c64"
        iq.astype("<c8", copy=False).tofile(source)
        if mode == "inmarsat-c":
            output = _sniff("inmarsat-sniffer", source, work, rate, centre)
            yield from _safetynet(output, len(iq) / rate)
            return
        bursts = _sniff("iridium-sniffer", source, work, rate, centre)
        parser = decoder_programs.find("iridium-parser.py", readable_script=True)
        if parser is None:
            raise ReaderError("iridium-toolkit parser missing: check IRIDIUM_PARSER")
        yield from _broadcasts(parser, bursts, work, len(iq) / rate)
