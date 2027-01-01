"""Report DAB ensemble and service IDs from a text scan (ETSI EN 300 401)."""

import re
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

import numpy as np

from airsweeper import decoder_programs, diagnostics
from airsweeper.listen_readers import ReaderError

NAME = "welle-cli"
VERSION = 1
RATE = 2_048_000


def _run(work, args, timeout):
    if not decoder_programs.find(NAME):
        raise ReaderError("welle-cli missing")
    try:
        if args == ["-v"]:
            return diagnostics.run_program(
                [NAME, *args],
                cwd=work,
                env=diagnostics.decoder_env(HOME=work),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=timeout,
                check=True,
            )
        from airsweeper.listen.decoder import capture

        return capture([NAME, *args], cwd=work, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise ReaderError("welle-cli timed out") from None
    except OSError, subprocess.SubprocessError:
        raise ReaderError("welle-cli failed") from None


def _probe(work):
    # The empty programme argument must skip the playback loop. Accept the
    # release tag or its git describe --long form, not unverified later builds.
    banner = _run(work, ["-v"], 5).stderr.partition(b"\n")[0]
    if not re.fullmatch(rb"welle-cli v?2\.7(?:-0-g512558d[0-9a-f]*)?", banner):
        raise ReaderError("welle-cli incompatible")


def status() -> str:
    """Probe the version only. Do not open a receiver or pass through diagnostics."""
    with TemporaryDirectory() as work:
        try:
            _probe(work)
        except ReaderError as error:
            return str(error).removeprefix("welle-cli ")
    return "available"


def read(iq, rate, mode):
    """Measure one snapshot without selecting a programme or retaining content."""
    if mode != "dab-cli" or rate != RATE or not iq.size:
        raise ValueError("expected a dab-cli channel at 2048000 Hz")
    with TemporaryDirectory() as work:
        _probe(work)
        # File mode loops until the service list fills, then exits after three
        # more seconds. Bound the snapshot and the wait on an unsynchronised cut.
        samples = np.ascontiguousarray(iq[: 10 * RATE], dtype=np.complex64).view(np.float32)
        peak = float(np.max(np.abs(samples)))
        if not np.isfinite(peak) or peak == 0:
            raise ReaderError("invalid DAB samples")
        source = Path(work) / "channel.u8.iq"
        np.rint(samples / peak * 127 + 128).astype(np.uint8).tofile(source)
        # No programme, TII, dumps, test decoder or web server. A non-empty
        # programme (including the upstream default) would select audio.
        result = _run(work, ["-T", "-p", "", "-f", source.name], 25)
    services = {
        int(value, 16)
        for value in re.findall(rb"(?m)^New Service: 0x([0-9a-fA-F]{1,8})$", result.stdout)
    }
    ensembles = {
        int(value, 16)
        for value in re.findall(rb"(?m)^Ensemble name id: ([0-9a-fA-F]{1,4})$", result.stdout)
    }
    if not services or not ensembles:
        raise ReaderError("unexpected welle-cli output")
    # These scan lines do not associate individual services with an ensemble.
    # Keep the count but do not publish an ambiguous association.
    identifiers = (
        {"ensemble_id": next(iter(ensembles)), "service_ids": sorted(services)}
        if len(ensembles) == 1
        else {}
    )
    yield (
        0.0,
        None,
        {
            "certainty": "measured",
            "timing": "window",
            **identifiers,
            "measurements": [{"name": "dab_services", "value": len(services), "unit": "count"}],
        },
    )
