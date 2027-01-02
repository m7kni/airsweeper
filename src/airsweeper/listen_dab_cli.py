"""Report DAB ensemble, service IDs, label and time from welle-cli (ETSI EN 300 401).

Public output format: AlbrechtL/welle.io src/welle-cli/welle-cli.cpp.
"""

import json
import re
import subprocess
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory

import numpy as np

from airsweeper import decoder_programs, diagnostics
from airsweeper.listen_readers import ReaderError

NAME = "welle-cli"
VERSION = 2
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


def _label(raw, limit):
    try:
        text = raw.decode("utf-8").strip()
    except UnicodeDecodeError:
        return None
    return text if len(text) <= limit and text.isprintable() else None


def _public_fields(output, diagnostics=b"", service_ids=()):
    fields = {}
    labels = {
        label
        for raw in re.findall(rb"(?m)^Ensemble label: (.+)$", output)
        if (label := _label(raw, 64)) is not None
    }
    if len(labels) == 1:
        fields["ensemble_label"] = labels.pop()
    known = set(service_ids)
    service_labels = {}
    for raw_sid, raw in re.findall(rb"(?m)^\s*\[0x([0-9a-fA-F]{1,8})\] ([^\r\n]+)$", diagnostics):
        if b" DLS: " in b" " + raw or raw.startswith((b"DLS:", b"rate ")):
            continue
        sid = int(raw_sid, 16)
        if known and sid not in known:
            continue
        text = _label(raw.split(b" [", 1)[0], 64)
        if text is not None:
            service_labels[sid] = text
    if service_labels:
        fields["service_labels"] = [
            {"id": sid, "labels": [label]} for sid, label in sorted(service_labels.items())
        ]
    dls = {}
    for source in (output, diagnostics):
        for raw_sid, raw in re.findall(rb"(?m)^\[0x([0-9a-fA-F]{1,8})\] DLS: ([^\r\n]+)$", source):
            sid = int(raw_sid, 16)
            if known and sid not in known:
                continue
            text = _label(raw, 128)
            if text is not None:
                dls[(sid, text)] = {"service_id": sid, "text": text}
    if dls:
        fields["dls"] = [dls[key] for key in sorted(dls)]
    for line in output.splitlines():
        if not line.startswith(b'{"UTCTime":') or len(line) > 256:
            continue
        try:
            row = json.loads(line)["UTCTime"]
            keys = ("year", "month", "day", "hour", "minutes", "seconds")
            if not isinstance(row, dict) or not all(type(row.get(key)) is int for key in keys):
                continue
            datetime(*(row[key] for key in keys))  # Reject impossible dates and oversized integers.
        except ValueError, OverflowError:
            continue
        fields["dab_time"] = {key: row[key] for key in keys}
        break
    return fields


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
        {
            "ensemble_id": next(iter(ensembles)),
            "service_ids": sorted(services),
            "parties": [
                {
                    "scheme": "dab-eid",
                    "role": "sender",
                    "value": f"{next(iter(ensembles)):04X}",
                }
            ],
            **_public_fields(result.stdout, result.stderr, sorted(services)),
        }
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
