"""Explicit offline aviation measurements and ICAO Annex 10 volume IV Mode S checks.

The wire contracts are dumpvdl2 2.7.0, dumphfdl 1.7.0, f00b4r0/acarsdec 4.7
and wiedehopf/readsb 3.16.23. No receiver, network output or raw payload storage.
"""

import json
import math
import re
import subprocess
from tempfile import TemporaryDirectory

from airsweeper import decoder_programs, diagnostics
from airsweeper.listen_readers import ReaderError

VERSION = 1
OFFLINE_AVIATION = {
    "dumpvdl2": ("air_cli", 105000),
    "dumphfdl": ("air_cli", 12000),
    "acarsdec": ("air_cli", 48000),
    "readsb": ("air_cli", 2400000),
}
# All four tools omit rejected frames. Per-message errors are not failed frame totals.
COUNTED_MODES = frozenset()
_VERSIONS = {"dumpvdl2": "2.7.0", "dumphfdl": "1.7.0", "acarsdec": "4.7"}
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
                event = _mode_s(line) if mode == "readsb" else _measurement(mode, line)
            except KeyError, TypeError, ValueError, OverflowError, RecursionError:
                raise ReaderError(f"{mode} invalid output") from None
            if event is not None:
                check, fields = event
                yield (
                    start / rate,
                    check,
                    {"timing": "window", "time_window_s": len(part) / rate, **fields},
                )
