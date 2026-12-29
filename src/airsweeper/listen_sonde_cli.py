"""Explicit offline IQ readers from radiosonde_auto_rx v1.9.1, separate from harvest."""

import io
import json
import os
import shutil
import subprocess
import wave
from pathlib import Path

import numpy as np

from airsweeper.listen_readers import ReaderError

NAME = "listen_sonde_cli"
VERSION = 1
RATE = 48000
# auto_rx imet/imet4iq.c and demod/mod/{imet54,lms6X,meisei100}mod.c.
# The IQ option is case sensitive. IMET5 may report after error correction alone.
IQ_PROGRAMS = {
    "imet4": ("imet4iq", "--iq", "0.0", "--lpIQ", "--dc"),
    "imet54": ("imet54mod", "--IQ", "0.0", "--lpIQ", "--ecc", "--ptu"),
    "lms6": ("lms6Xmod", "--IQ", "0.0", "--lpIQ"),
    "meisei": ("meisei100mod", "--IQ", "0.0", "--lpIQ", "--dc", "--ecc", "--ptu"),
}
IQ_REPORTS = {
    "imet4": ("IMET", "GPS and PTU CRC"),
    "imet54": ("IMET5", "CRC or ECC"),
    "lms6": ("LMS", "frame CRC"),
    "meisei": ("MEISEI", "BCH"),
}


def iq_program(mode):
    """Locate a standalone decoder without opening a device or starting a process."""
    program = IQ_PROGRAMS[mode][0]
    folder = Path(os.getenv("AUTORX_DIR", "/usr/share/radiosonde_auto_rx"))
    return shutil.which(program) or shutil.which(str(folder.absolute() / program))


def records(lines, mode):
    """Map the external type to the listen mode without inventing a transmitter identity."""
    from airsweeper import listen_sondes

    kind, _ = IQ_REPORTS[mode]
    for line in lines.splitlines():
        line = line.lstrip()
        if not line.startswith(b"{"):
            continue  # The programs also write human-readable diagnostics to stdout.
        try:
            fields = next(listen_sondes.records(line, kind.lower()), None)
        except RecursionError:
            fields = None
        if fields is None:
            try:
                item = json.loads(line)
            except ValueError, RecursionError:
                item = None
            if isinstance(item, dict) and item.get("encrypted"):
                continue
            raise ReaderError(f"{IQ_PROGRAMS[mode][0]} incompatible JSON")
        raw = fields["telemetry"]
        if not (
            raw.get("type") == kind
            and isinstance(raw.get("id"), str)
            and raw["id"].strip()
            and type(raw.get("frame")) is int
        ):
            raise ReaderError(f"{IQ_PROGRAMS[mode][0]} incompatible JSON")
        fields["type"] = mode
        if "position_format" in fields:
            fields["position_format"] = mode
        if mode == "imet4" or (mode == "meisei" and raw["id"] in ("IMS100-xxxxxx", "RS11G-xxxxxx")):
            fields["parties"] = []
        yield fields


def read(iq, rate, mode):
    """Yield relative times and checked balloon reports from a centred IQ channel."""
    from airsweeper.listen.decoder import capture
    from airsweeper.listen_sondes import _timed

    if mode not in IQ_PROGRAMS or rate != RATE or not len(iq):
        raise ValueError("expected a tuned sonde channel at 48000 Hz")
    program, *flags = IQ_PROGRAMS[mode]
    executable = iq_program(mode)
    if not executable:
        raise ReaderError(f"{program} missing: check PATH or AUTORX_DIR")
    data = io.BytesIO()
    with wave.open(data, "wb") as wav:
        wav.setparams((2, 2, RATE, 0, "NONE", ""))
        for start in range(0, len(iq), RATE):
            chunk = iq[start : start + RATE]
            stereo = np.column_stack((chunk.real, chunk.imag))
            wav.writeframesraw((np.clip(stereo, -1, 1) * 30000).astype("<i2").tobytes())
    try:
        output = capture(
            [str(Path(executable).absolute()), *flags, "--json"], input=data.getvalue(), timeout=90
        )
    except subprocess.CalledProcessError as exc:
        raise ReaderError(f"{program} exited with status {exc.returncode}") from None
    except subprocess.TimeoutExpired:
        raise ReaderError(f"{program} timed out") from None
    except OSError:
        raise ReaderError(f"{program} failed to start") from None
    # All four v1.9.1 WAV readers acknowledge the header even on silence.
    if b"sample_rate: 48000" not in output.stderr[:4096].splitlines():
        raise ReaderError(f"{program} incompatible WAV reader")
    rows = records(output.stdout, mode)
    for delay, fields in _timed(rows, mode, len(iq) / rate, (len(iq) - 1) / rate):
        yield delay, IQ_REPORTS[mode][1], fields
