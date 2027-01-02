"""Offline, explicit opt-in export. Never invoked by the recorder or analysis worker."""

from __future__ import annotations

import csv
import errno
import fcntl
import hashlib
import json
import os
import shlex
import shutil
import tempfile
import time
import wave
from collections.abc import Generator, Sequence
from compression import zstd
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import TypedDict

import numpy as np

from airsweeper import (
    decoder_programs,
    diagnostics,
    dmr_keyring,
    listen_air_cli,
    listen_dmr,
    listen_store,
    telemetry,
)
from airsweeper.config import Content
from airsweeper.listen import analogue
from airsweeper.listen import frames as speech
from airsweeper.listen.bank import IQ, RATE, TETRA_PASSBAND_HZ, extract, extract_band, stretches
from airsweeper.listen.decoder import FLAGS, Call, Decoder, Dsd, decode, run
from airsweeper.listen.positions import Fix, aprs, embedded
from airsweeper.listen.recordings import Cut, find
from airsweeper.listen.sync import receive, transmissions
from airsweeper.listen_air_cli import OFFLINE_AVIATION
from airsweeper.listen_bundled import OFFLINE_DECODERS
from airsweeper.listen_devices import DEVICES, packets_with_checks
from airsweeper.listen_devices import LISTEN_DEVICES as DEVICE_MODES
from airsweeper.listen_metadata import partial_event, same_dmr_report
from airsweeper.listen_readers import NARROW_MODES, OFFLINE_PICTURE_READERS, ReaderError, reader
from airsweeper.storage import Folder

FIELDS = (
    "utc",
    "onset_utc",
    "time_basis",
    "time_window_s",
    "mhz",
    "mode",
    "status",
    "seconds",
    "slot",
    "source",
    "destination",
    "receiver",
    "file",
    "recording",
    "headers",
    "encrypted",
    "privacy_evidence",
    "protection",
    "key_source",
    "default_key",
    "access_restricted",
    "algorithm",
    "key_id",
    "frequency_hz",
    "dbfs",
    "code",
    "ctcss_hz",
    "dcs_code",
    "inverted",
    "alternatives",
    "measurements",
    "snr_db",
    "decoder",
    "decoder_version",
    "sample_offset",
    "width_hz",
    "level_db",
)
MODES = {"ysf": "fusion", "p25-1": "p25", "p25-2": "p25p2", "x2-tdma": "x2"}


DATA_MODES = (
    *(m for m in NARROW_MODES if m not in DEVICES),
    "dmr-data",
    *DEVICES,
    "mpt",
    "telemetry-4fsk",
    "dcs",
    "p25-data",
    "smartnet",
    "edacs",
    "dpmr-data",
    "fusion-data",
    "tetra-bsch",
    "dstar-data",
    "m17-data",
    "nxdn-data",
)
# DATA_MODES also describes the data readers shared with harvest.
LISTEN_DEVICES = DEVICE_MODES | OFFLINE_AVIATION | OFFLINE_DECODERS
_LISTEN_DATA_MODES = (
    *DATA_MODES,
    *OFFLINE_PICTURE_READERS,
    *OFFLINE_AVIATION,
    *OFFLINE_DECODERS,
    "rds",
)


def _csv_text(text: str) -> str:
    return "'" + text if text.lstrip().startswith(("=", "+", "-", "@")) else text


@contextmanager
def workspace(out: Path) -> Generator[Path]:
    """Hold an exclusive lock while cleaning our abandoned scratch and publishing files."""
    out.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(out, os.O_RDONLY)
    try:
        if os.fstat(fd).st_mode & 0o077:
            raise ValueError(
                f"output folder must be private, run chmod 700 -- {shlex.quote(str(out))}"
            )
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        for path in out.glob(".listen-*"):
            if not path.is_symlink() and (path / ".airsweeper-scratch").is_file():
                shutil.rmtree(path)
        with tempfile.TemporaryDirectory(dir=out, prefix=".listen-") as name:
            work = Path(name)
            (work / ".airsweeper-scratch").touch()
            yield work
    finally:
        os.close(fd)


def _encode(
    folder: Path, call: Call, when: datetime, hz: int, mode: str, codec: str, number: int
) -> str:
    if call.encrypted or call.wav is None:
        return ""
    name = f"{when:%Y%m%dT%H%M%S%f}Z_{hz}_{mode}_s{call.slot or 0}_tg{call.talkgroup or 'unknown'}_src{call.source or 'unknown'}_{number}.{codec}"
    # The frames share the audio verdict, including unknown privacy.
    archive = call.frames
    if codec == "wav":
        # The harvest joins owned PCM before encoding the complete call.
        if archive:
            shutil.copyfile(call.wav, folder / name)
            speech.append_pcm(folder / name, archive)
        else:
            os.link(call.wav, folder / name)
        return name
    options = (
        ["-c:a", "libmp3lame", "-b:a", "32k"]
        if codec == "mp3"
        else ["-c:a", "aac", "-b:a", "32k", "-f", "adts"]
    )
    run(
        [
            "ffmpeg",
            "-nostdin",
            "-loglevel",
            "error",
            "-threads",
            "1",
            "-i",
            str(call.wav),
            "-map_metadata",
            "-1",
            "-ac",
            "1",
            *options,
            name,
        ],
        folder,
        call.seconds,
    )
    if not (folder / name).stat().st_size:
        raise ValueError("ffmpeg produced an empty audio file")
    if codec == "mp3" and archive:
        speech.attach(folder / name, archive)
    return name


@dataclass
class Batch:
    """One recording interval on one frequency, including silent intervals."""

    calls: list[dict] = field(default_factory=list)
    positions: list[dict] = field(default_factory=list)
    retry: list[int] = field(default_factory=list)
    messages: list[dict] = field(default_factory=list)
    observations: list[dict] = field(default_factory=list)
    data_saved: bool = False
    files: list[str] = field(default_factory=list)  # The window of each file that was read.
    checks: tuple[int, int] | None = None  # Passed and failed checks, not retained rows.


def _rds_text(content: Content | None) -> bool:
    return content is not None and any(kind in ("rds", "wfm") for kind in content.store_for)


_STANDALONE_PACKET_ADAPTERS = frozenset(
    (
        "packet-300",
        "packet-2400",
        "packet-2400-j",
        "packet-4800",
        "packet-19200",
        "packet-38400",
        "sat-telemetry",
    )
)


def _reader_revision(mode: str) -> int | str | None:
    """Replay retained data for changed readers and standalone storage rules only."""
    if mode == "auto":
        from airsweeper.listen.dstar import VERSION as dstar_version

        return f"dmr.{listen_dmr.VERSION}+ax25.{reader('ax25').VERSION}+dstar.{dstar_version}"
    if mode in ("dmr", "dmr-data"):
        return listen_dmr.VERSION
    if mode == "p25-data":
        from airsweeper.listen import p25

        return p25.VERSION
    if mode == "p25-1":
        return 1  # Single-LDU2 encryption detection changed.
    if mode == "nxdn-data":
        from airsweeper.listen import nxdn

        return nxdn.VERSION
    if mode == "dpmr-data":
        from airsweeper.listen import dpmr

        return dpmr.VERSION
    if mode == "edacs":
        from airsweeper.listen import edacs

        return edacs.VERSION
    if mode == "smartnet":
        from airsweeper.listen import smartnet

        return smartnet.VERSION
    if mode == "m17-data":
        from airsweeper.listen.m17 import VERSION as m17_version

        return m17_version
    if mode == "mpt":
        from airsweeper import listen_mpt

        return listen_mpt.VERSION
    if mode == "tetra-bsch":
        from airsweeper.listen.tetra import VERSION

        return VERSION
    if mode == "fusion-data":
        from airsweeper.listen.fusion import VERSION

        return VERSION
    if mode in ("dstar", "dstar-data"):
        from airsweeper.listen.dstar import VERSION

        return VERSION
    if mode == "m17":
        return 1  # Replay voice windows to retain checked GNSS motion.
    if mode in ("aprs", "ax25", "il2p", "fx25"):
        return reader("ax25" if mode == "aprs" else mode).VERSION
    if mode in _STANDALONE_PACKET_ADAPTERS:
        if mode == "sat-telemetry":
            return f"{reader('ax25').VERSION}+{reader(mode).VERSION}"
        return reader("ax25").VERSION
    if mode == "flex":
        return f"{reader(mode).VERSION}+{decoder_programs.optional_fingerprint('multimon-ng')}"
    if mode in ("acars", "vdl2", "pocsag", "sensor-rtl433"):
        return reader(mode).VERSION
    if mode == "iridium":
        return reader(mode).BAND_VERSION
    if mode in (
        "orbcomm",
        "inmarsat-c",
        "inmarsat-aero-600",
        "inmarsat-aero-1200",
        "inmarsat-aero-10500",
        "inmarsat-aero-8400",
        "lrpt",
        "hrpt",
    ):
        return reader(mode).VERSION
    if mode in ("dgps", "msf60", "dcf77", "tdf162"):
        return reader(mode).VERSION
    if mode in ("imet4", "imet54", "lms6", "meisei"):
        return reader(mode).VERSION
    if mode in ("iridium-sniffer", "inmarsat-sniffer"):
        from airsweeper import listen_space_sniffers

        return listen_space_sniffers.VERSION
    if mode in ("toyota-tpms", "x3d", "eurochron"):
        return 1  # The device decoders did not change, only the standalone writer.
    return None


def _window(cut: Cut, hz: int, mode: str, codec: str) -> str:
    """Name one file's part in a run, whatever it is read with.

    The header's logical dataset path survives archival behind a symlink.
    Group an uncropped final interval with later versions of a growing file.
    """
    stop = None if cut.stop == cut.source_samples else cut.stop
    scope = (str(cut.data.absolute()), cut.first, stop, hz, mode, codec)
    return hashlib.sha256(json.dumps(scope).encode()).hexdigest()


def _checkpoint(
    cut: Cut,
    hz: int,
    mode: str,
    codec: str,
    batches: dict[str, Batch],
    out: Path | None,
    content: Content | None = None,
    *,
    reader_revision: int | str | None = None,
) -> str:
    """Version the explicit settings. Dataclass additions must not invalidate a run."""
    settings = {
        "version": 1,
        "first": cut.first,
        "stop": cut.stop,
        "hz": hz,
        "mode": mode,
        "codec": codec,
    }
    if reader_revision is not None:
        settings["reader_revision"] = reader_revision
    if mode == "rds":
        settings["include_text"] = _rds_text(content)
    if mode == "tetra-bsch":
        # Recut completed inputs that used the narrow voice filter.
        settings["passband_hz"] = TETRA_PASSBAND_HZ
    elif mode == "wefax":
        # Replay windows previously marked complete after exporting just the first chart.
        settings["version"] = 2
    if mode in ("auto", "dmr", "dmr-data") and (keyring := dmr_keyring.load().fingerprint()):
        # A changed access word means that this window can be read again.
        settings["dmr_keyring"] = keyring
    others = [(file, file.data.stat()) for file in cut.files[1:]]
    if others:
        # A stream is read again when a file joins it. Files on their own keep their old key.
        settings["then"] = [
            (
                str(file.data),
                file.start.isoformat(),
                file.first,
                file.stop,
                file.datatype,
                file.scale,
                file.frames,
                info.st_size,
                info.st_mtime_ns if out is None else 0,
            )
            for file, info in others
        ]
    if out is None:
        info = cut.data.stat()
        settings.update(
            data=str(cut.data),
            start=cut.start.isoformat(),
            rate=cut.rate,
            centre=cut.centre,
            width=cut.width,
            datatype=cut.datatype,
            scale=cut.scale,
            frames=cut.frames,
            receiver=cut.receiver,
            size=info.st_size,
            mtime_ns=info.st_mtime_ns,
        )
    else:
        info = cut.data.stat()
        window = _window(cut, hz, mode, codec)
        settings.update(
            recording=listen_store.identity(cut.recording()),
            output=str(out.resolve()),
            start=cut.start.isoformat(),
            rate=cut.rate,
            centre=cut.centre,
            width=cut.width,
            datatype=cut.datatype,
            scale=cut.scale,
            frames=cut.frames,
            receiver=cut.receiver,
            compressed=cut.compressed,
            known_end=cut.known_end,
            size=info.st_size,
            channel_rate=cut.rate
            if mode == "iridium"
            else (LISTEN_DEVICES[mode][1] if mode in LISTEN_DEVICES else analogue.rate(mode)),
        )
        digest = hashlib.sha256(json.dumps(settings, sort_keys=True).encode()).hexdigest()
        stamp = (info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns)
        for _, info in others:
            stamp += (info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns)
        return f"window:{window}:{digest}:" + hashlib.sha256(json.dumps(stamp).encode()).hexdigest()
    key = hashlib.sha256(json.dumps(settings, sort_keys=True).encode()).hexdigest()
    if key in batches or not batches or "dmr_keyring" in settings:
        return key
    if out is None:
        # Old loose reports keyed the Python spelling of the original eleven
        # fields. Rebuild only those bytes, independently of the current Cut.
        names = [
            "data",
            "start",
            "rate",
            "centre",
            "width",
            "datatype",
            "scale",
            "first",
            "stop",
            "frames",
            "receiver",
        ]
        for fields in (
            names,
            [*names, "source_start", "source_samples", "source_centre", "checksum"],
        ):
            values = ", ".join(f"{name}={getattr(cut, name)!r}" for name in fields)
            old = f"(Cut({values}), {settings['size']}, {settings['mtime_ns']}, {hz!r}, {mode!r}, {codec!r})"
            previous = hashlib.sha256(old.encode()).hexdigest()
            if previous in batches:
                batches[key] = batches.pop(previous)
                break
    return key


def _worker(
    parent: dict | None,
    cut: Cut,
    hz: int,
    path: Path,
    mode: str,
    codec: str,
    decoder: Decoder,
    previous: Batch | None,
    upgrade: bool,
    database: bool,
    content: Content | None = None,
) -> Batch:
    def read() -> Batch:
        return _channel(cut, hz, path, mode, codec, decoder, previous, upgrade, database, content)

    if not parent:
        return read()
    with diagnostics.operation(None, parent, "worker") as active:
        if not active:
            return read()
        active.job.phase("decode")
        began = time.monotonic()
        with active.job.reader(mode):
            batch = read()
        count = sum(map(len, (batch.calls, batch.positions, batch.messages, batch.observations)))
        active.job.rows(count)
        passed, failed = 0, 0
        if mode in ("rds", "ramses2", "ffsk-3b28"):
            passed, failed = batch.checks if batch.checks is not None else (0, None)
        active.job.stage(
            "decode",
            time.monotonic() - began,
            decoder=mode,
            passed=passed,
            failed=failed,
            results=count,
        )
        active.job.outcome(mode, count, failed=bool(batch.retry))
        if batch.retry:
            active.error = "ExitCode"
            active.reported = True
        return batch


def _channel(
    cut: Cut,
    hz: int,
    path: Path,
    mode: str,
    codec: str,
    decoder: Decoder,
    previous: Batch | None,
    upgrade: bool = False,
    database: bool = False,
    content: Content | None = None,
) -> Batch:
    if not path.stat().st_size:
        return Batch()
    iq = np.memmap(path, dtype=np.complex64, mode="r")
    try:
        return decode_channel(
            cut,
            hz,
            iq,
            mode,
            codec,
            decoder,
            work=path.parent,
            previous=previous,
            upgrade=upgrade,
            database=database,
            aprs_reports=database,
            content=content,
            iridium_band=mode == "iridium",
        )
    except ReaderError as error:
        if mode in OFFLINE_DECODERS:
            raise
        # No partial packets or artificial voice calls. A fresh pass reads the channel again.
        diagnostics.failure(error)
        return Batch(retry=[0])


def _canonical(mode: str) -> str:
    return {name: key for key, name in MODES.items()}.get(mode, mode)


def rds_with_checks(
    iq: IQ, rate: int, *, content: Content | None = None
) -> tuple[list[tuple[int, dict]], tuple[int, int] | None]:
    """Return RDS window offsets in samples, service fields and (passed, failed) blocks.

    A narrow channel cannot supply checks. A wide channel without lock has zero
    trials. Count checked words even when no service fields can be assembled.
    """
    from airsweeper.detectors import broadcast

    if rate < 120000:
        return [], None
    include_text = _rds_text(content)
    size = round(rate * broadcast.RDS_S)
    rows = []
    passed = failed = 0
    for first in range(0, iq.size, size):
        blocks, (good, bad) = broadcast.blocks_with_checks(iq[first : first + size], rate)
        passed += good
        failed += bad
        service = broadcast.metadata(blocks, include_text=include_text)
        if not service:
            continue
        fields = {"type": "rds", "blocks": len(blocks), **service}
        if text := service.get("radiotext"):
            # The private writer indexes only the typed text field. Never pass raw blocks.
            fields["text"] = text
        rows.append((first, fields))
    return rows, (passed, failed)


def _packet_position(row: dict, format_: str, coordinates: dict) -> dict:
    fields = row["decoded"]
    return dict(
        row,
        format=format_,
        latitude=coordinates["latitude"],
        longitude=coordinates["longitude"],
        **{
            name: fields[key]
            for name, key in (
                ("altitude", "altitude_m"),
                ("speed", "speed_kmh"),
                ("course", "course_deg"),
            )
            if key in fields
        },
    )


def _recording_context(cut: Cut):
    """Full recording context for readers with a recording-level noise bound."""
    from airsweeper.detectors.base import Context

    samples = sum(file.source_samples or 0 for file in cut.files)
    if not samples:
        return None
    return Context(cut.source_centre or cut.centre, cut.rate, samples / cut.rate)


def decode_channel(
    cut: Cut,
    hz: int,
    iq: IQ,
    mode: str = "auto",
    codec: str = "mp3",
    decoder: Decoder | None = None,
    *,
    work: Path,
    previous: Batch | None = None,
    upgrade: bool = False,
    database: bool = True,
    channel_rate: int | None = None,
    aprs_reports: bool = False,
    content: Content | None = None,
    iridium_band: bool = False,
) -> Batch:
    """Opt in to private content for one contiguous channel. Broadcast FM needs 240 kHz and other voice needs 48 kHz.

    Device modes use their bank rate unless channel_rate is supplied. For an entire
    Iridium band, set iridium_band and pass the contiguous samples at cut.rate.
    The rds API takes
    a centred FM channel (240 kHz by default) and the caller's content configuration.
    A narrow RDS channel returns no rows and unavailable checks rather than zero trials.
    It never writes audio and returns RadioText only for an explicit RDS or WFM opt-in.
    Sample zero is cut.start. The source file is never reopened. Give each job a
    private staging directory. The APRS position reader remains fixes-only unless
    aprs_reports selects private packet output. Publish audio before saving
    the batch. Passing a previous batch returns only its retried stretches.
    Use upgrade to recover data for completed calls without replacing audio.
    Database output uses stable names, loose reports use descriptive names.
    """
    if iq.ndim != 1 or iq.dtype != np.complex64:
        raise ValueError("expected one complex64 channel")
    mode = _canonical(mode)
    if (
        mode not in analogue.PROFILES
        and mode not in FLAGS
        and mode not in ("auto", "aprs", *_LISTEN_DATA_MODES)
    ):
        raise ValueError("unknown channel mode")
    if codec not in ("mp3", "aac", "wav") or hz <= 0 or cut.start.utcoffset() is None:
        raise ValueError("use mp3 or aac, positive Hz and a recording time with a UTC offset")
    work = work.resolve()
    if not work.is_dir() or work.stat().st_mode & 0o077:
        raise ValueError("channel work folder must be private")
    start_utc = cut.start.astimezone(UTC)
    batch = Batch()
    calls, positions = batch.calls, batch.positions
    if not iq.size or (previous is not None and not previous.retry and not upgrade):
        return batch

    if mode == "rds":
        from airsweeper.detectors import broadcast

        rate = 240000 if channel_rate is None else channel_rate
        if rate <= 0 or not database:
            raise ValueError("RDS needs a positive channel rate and database output")
        rows, batch.checks = rds_with_checks(iq, rate, content=content)
        for first, fields in rows:
            batch.messages.append(
                {
                    "utc": (start_utc + timedelta(seconds=first / rate)).isoformat(),
                    "frequency_hz": hz,
                    "mode": mode,
                    "sample_offset": cut.first + round(first * cut.rate / rate),
                    "decoder": broadcast.BroadcastFm.name,
                    "decoder_version": broadcast.BroadcastFm.version,
                    "check": "RDS block checks and offset sequence",
                    "passed": True,
                    "decoded": fields,
                }
            )
        return batch

    if mode in LISTEN_DEVICES:
        rate = LISTEN_DEVICES[mode][1] if channel_rate is None else channel_rate
        if mode == "iridium" and iridium_band:
            rate = cut.rate
        if rate <= 0 or not database:
            raise ValueError("device modes need a positive rate and database output")
        if mode in OFFLINE_DECODERS:
            from airsweeper import listen_bundled

            reports = (
                (delay, check, fields, mode, listen_bundled.VERSION)
                for delay, check, fields in listen_bundled.read(iq, rate, mode, start_utc, hz)
            )
        elif mode in OFFLINE_AVIATION:
            reports = (
                (delay, check, fields, mode, listen_air_cli.VERSION)
                for delay, check, fields in listen_air_cli.read(iq, rate, mode, hz=hz)
            )
        elif mode == "mains-energy":
            reports, batch.checks = packets_with_checks(
                iq, rate, mode, context=_recording_context(cut)
            )
        else:
            reports, batch.checks = packets_with_checks(
                iq,
                rate,
                mode,
                start=start_utc,
                hz=hz,
                work=work,
                context=_recording_context(cut),
                **({"partials": True} if mode == "sensor-rtl433" else {}),
                **({"band_width": cut.width} if iridium_band else {}),
            )
        event_indices: dict[int, int] = {}
        for index, (delay, check, fields, name, version) in enumerate(reports):
            row = {
                "utc": (start_utc + timedelta(seconds=delay)).isoformat(),
                "frequency_hz": hz,
                "mode": mode,
                "sample_offset": cut.first + round(delay * cut.rate),
                "decoder": name,
                "decoder_version": (
                    f"{version}+ax25.{reader('ax25').VERSION}"
                    if mode in _STANDALONE_PACKET_ADAPTERS
                    else str(version)
                ),
            }
            if "partial_decode" in fields:
                # Keep the channel's provenance and separate same-sample reports.
                sample = row["sample_offset"]
                row["event_index"] = event_indices.get(sample, 0)
                if check is not None or fields.keys() & row.keys():
                    raise ValueError("invalid partial packet")
                batch.messages.append(partial_event({**row, **fields}))
                event_indices[sample] = row["event_index"] + 1
                continue
            row.update(passed=bool(check), check=check, decoded=fields)
            if mode == "sigfox":
                # Different carriers can start on the same input sample.
                row["event_index"] = fields["offset_hz"]
            if mode == "iridium" and iridium_band:
                # Distinct carriers can have the same parser timestamp.
                sample = row["sample_offset"]
                row["event_index"] = event_indices.get(sample, 0)
                event_indices[sample] = row["event_index"] + 1
            if "frame_index" in fields and mode == "ardop":
                row["event_index"] = fields["frame_index"]
            if "slot_utc" in fields:
                row["event_index"] = fields["slot_index"]
            elif fields.get("timing") == "window":
                row["event_index"] = index
            if check:
                if (
                    mode
                    in (
                        "beacon-406",
                        "beacon-406-sgb",
                        "iridium",
                        "dgps",
                        "rs41",
                        "dfm",
                        "m10",
                        "m20",
                        "imet4",
                        "imet54",
                        "lms6",
                        "meisei",
                        "ads-b",
                        "mode-s",
                        "uat",
                        "dumphfdl",
                        "inmarsat-aero-600",
                        "inmarsat-aero-1200",
                        "inmarsat-aero-10500",
                        "inmarsat-aero-8400",
                    )
                    and "latitude" in fields
                ):
                    format_ = (
                        fields.get("position_format") or mode
                        if mode
                        in (
                            "dumphfdl",
                            "inmarsat-aero-600",
                            "inmarsat-aero-1200",
                            "inmarsat-aero-10500",
                            "inmarsat-aero-8400",
                        )
                        else mode
                    )
                    positions.append(_packet_position(row, format_, fields))
                elif (
                    mode in ("lora", "meshtastic", "meshcore")
                    and (position_format := fields.get("position_format"))
                    in listen_store.POSITION_CHECKS
                    and "latitude" in fields
                    and "longitude" in fields
                ):
                    positions.append(_packet_position(row, position_format, fields))
                else:
                    batch.messages.append(row)
            else:
                for key in ("modulation", "sync", "symbol_rate", "layout"):
                    if key in fields:
                        row[key] = fields[key]
                batch.observations.append(row)
        return batch

    if mode == "fusion-data":
        from airsweeper.listen.fusion import read

        return read(iq, cut, hz)

    if mode == "tetra-bsch":
        from airsweeper.listen.tetra import read

        return read(iq, cut, hz, partials=database)

    if mode == "dstar-data":
        from airsweeper.listen.dstar import read

        return read(iq, cut, hz)

    if mode == "m17-data":
        from airsweeper.listen.m17 import read

        return read(iq, cut, hz)

    if mode in ("p25-data", "smartnet", "edacs", "dpmr-data", "nxdn-data"):
        from airsweeper.listen.control import read

        return read(iq, cut, hz, mode, partials=database)

    dmr_rows = None
    privacy = []

    def dmr_data():
        rows = listen_dmr.read(
            iq, RATE, hz=hz, privacy=privacy, partials=database, partial_blocks=database
        )[0]
        for delay, check, fields in rows:
            if previous is not None and previous.data_saved and not upgrade:
                continue
            if "partial_decode" in fields:
                row = {
                    "utc": (start_utc + timedelta(seconds=delay)).isoformat(),
                    "sample_offset": cut.first + round(delay * cut.rate),
                    "frequency_hz": hz,
                    "mode": "dmr",
                    "decoder": listen_dmr.NAME,
                    "decoder_version": str(listen_dmr.VERSION),
                }
                if check is not None or fields.keys() & row.keys():
                    raise ValueError("invalid partial packet")
                batch.messages.append(partial_event({**row, **fields}))
                continue
            if "position_format" in fields:
                positions.append(
                    dict(
                        fields,
                        format=fields["position_format"],
                        frequency_hz=hz,
                        utc=(start_utc + timedelta(seconds=delay)).isoformat(),
                        sample_offset=cut.first + round(delay * cut.rate),
                    )
                )
            batch.messages.append(
                {
                    "utc": (start_utc + timedelta(seconds=delay)).isoformat(),
                    "sample_offset": cut.first + round(delay * cut.rate),
                    "frequency_hz": hz,
                    "mode": "dmr",
                    "check": check,
                    "passed": True,
                    "decoder": listen_dmr.NAME,
                    "decoder_version": listen_dmr.VERSION,
                    "decoded": fields,
                }
            )
        return rows

    if mode == "dmr-data":
        dmr_data()
        return batch
    if mode == "dmr" and database:
        dmr_rows = dmr_data()

    if mode in DATA_MODES or (mode == "aprs" and database and aprs_reports):
        from airsweeper.listen_fields import PACKET_MODES, narrow, packets

        if database:
            packets = partial(packets, partials=True, context=_recording_context(cut), centre=hz)
        levels = {}
        packet_mode = "ax25" if mode == "aprs" else mode
        module = reader(packet_mode) if packet_mode in PACKET_MODES else None
        if mode == "dcs":
            from airsweeper import listen_squelch

            events = listen_squelch.read(iq, RATE)[0]
        else:
            events = (packets if module else narrow)(iq, RATE, packet_mode)
        if packet_mode == "pocsag-512-batch":
            from airsweeper.listen_paging_batch import report_rows

            reports = report_rows(events, retain=True)
        else:
            reports = ((mode, delay, check, fields) for delay, check, fields in events)
        copies: dict[tuple[int, str], int] = {}
        for report_mode, delay, check, fields in reports:
            metadata = {}
            if mode == "dcs":
                metadata = {
                    "sample_offset": cut.first + round(delay * cut.rate),
                    "decoder": fields["decoder"],
                    "decoder_version": fields["decoder_version"],
                }
            elif module:
                metadata.update(
                    decoder=module.NAME,
                    decoder_version=module.VERSION,
                    sample_offset=cut.first + round(delay * cut.rate),
                )
                if "partial_decode" in fields:
                    row = {
                        **metadata,
                        "utc": (start_utc + timedelta(seconds=delay)).isoformat(),
                        "frequency_hz": hz,
                        "mode": mode,
                    }
                    if check is not None or fields.keys() & row.keys():
                        raise ValueError("invalid partial packet")
                    batch.messages.append(partial_event({**row, **fields}))
                    continue
            elif mode == "mpt":
                from airsweeper import listen_mpt

                metadata.update(
                    decoder=listen_mpt.NAME,
                    decoder_version=listen_mpt.VERSION,
                    sample_offset=cut.first + round(delay * cut.rate),
                )
            if report_mode in ("pocsag", "flex"):
                # The writer already keys packets by checked bytes. Pages have no
                # frame_hex. Use immutable page fields and count only identical
                # copies at this sample. Decoder flags can depend on earlier pages.
                identity = listen_store.page_identity(fields)
                key = (cut.first + round(delay * cut.rate), identity)
                ordinal = copies.get(key, 0)
                copies[key] = ordinal + 1
                metadata["event_index"] = f"{identity}:{ordinal}"
                start = round(delay * RATE)
                length = fields.get("time_window_s", fields.get("duration_s"))
                stop = start + round(length * RATE)
                if start not in levels:
                    power = analogue.mean_power(iq[start:stop])
                    levels[start] = round(10 * np.log10(max(power, 1e-15)), 2)
                metadata.update(width_hz=18000, level_db=levels[start])
            row = {
                **metadata,
                "utc": (start_utc + timedelta(seconds=delay)).isoformat(),
                "frequency_hz": hz,
                "mode": report_mode,
                "check": check,
                "passed": bool(check),
                "decoded": fields,
            }
            if mode == "aprs" and not fields["aprs"]:
                continue
            if (
                check
                and packet_mode in ("ax25", "il2p", "fx25")
                and "latitude" in (report := fields.get("report", {}))
            ):
                positions.append(_packet_position(row, "aprs", report))
                continue
            if (
                mode in ("acars", "ais", "dsc-vhf", "dsc-mf")
                and check
                and fields.get("position_format") == mode
            ):
                # A position also writes its parent message. Keep the full block once.
                positions.append(_packet_position(row, mode, fields))
            else:
                batch.messages.append(row)
        return batch

    def position(fix: Fix, base: int) -> None:
        when = start_utc + timedelta(seconds=(base + fix.sample) / RATE)
        positions.append(
            {
                "utc": when.isoformat(),
                "frequency_hz": hz,
                "format": fix.protocol,
                **(
                    {"time_basis": "range", "time_window_s": fix.window}
                    if fix.window is not None
                    else {}
                ),
                "latitude": fix.latitude,
                "longitude": fix.longitude,
                **{
                    key: value
                    for key, value in (
                        ("altitude", fix.altitude_m),
                        ("speed", fix.speed_kmh),
                        ("course", fix.course_deg),
                    )
                    if value is not None
                },
            }
        )

    regions = None
    if (previous is None or upgrade) and mode in ("auto", "aprs"):
        regions = list(stretches(iq))
        for start, stop in regions:
            for fix in aprs(iq[start:stop]):
                position(fix, start)
    if mode == "aprs":
        return batch
    decoder = decoder or Dsd()
    fs = analogue.rate(mode)
    analogue_mode = mode in analogue.PROFILES
    if analogue_mode:
        intervals = analogue.intervals(iq, mode)
    elif regions is not None:
        intervals = transmissions(iq, mode, regions)
    else:
        intervals = transmissions(iq, mode)
    for tx in intervals:
        data_only = previous is not None and tx.first not in previous.retry
        if data_only and not upgrade:
            continue
        if tx.mode == "dmr" and dmr_rows is None:
            dmr_rows = (
                dmr_data() if database else listen_dmr.read(iq, RATE, hz=hz, privacy=privacy)[0]
            )
        nc, np_before = len(calls), len(positions)
        try:
            with tempfile.TemporaryDirectory(dir=work) as name:
                folder = Path(name)
                details = {}
                if analogue_mode:
                    decoded, details = analogue.render(folder, tx, iq)
                    fixes = []
                elif tx.mode == "dmr" and tx.first == 0 and tx.stop == iq.size:
                    # Only a whole-cut transmission shares the packet reader's filter edges.
                    decoded, fixes = decode(decoder, folder, tx, iq, dmr_rows)
                else:
                    decoded, fixes = decode(decoder, folder, tx, iq)
                if tx.mode == "dmr" and not database:
                    # Embedded GPS has its own FEC and stays clear even when voice is protected.
                    for at in range(tx.first, tx.stop, 4 * RATE):
                        data = iq[at : min(tx.stop, at + 5 * RATE)]
                        if data.size >= RATE // 4:
                            for fix in embedded(receive(data)):
                                if fix.sample < 4 * RATE:
                                    position(fix, at)
                for fix in fixes:
                    # The packet reader already saved this fix with its sender and time.
                    # It has a window in place of a time if no burst could be matched to it.
                    found = {
                        "protocol": fix.protocol,
                        "frequency_hz": hz,
                        "at": (tx.onset + fix.sample) / RATE,
                        "latitude": fix.latitude,
                        "longitude": fix.longitude,
                        "time_window_s": fix.window,
                    }
                    if not database or not any(
                        same_dmr_report(
                            found,
                            {
                                **fields,
                                "protocol": fields["position_format"],
                                "frequency_hz": hz,
                                "at": delay,
                            },
                        )
                        for delay, check, fields in dmr_rows or ()
                        if check and "position_format" in fields
                    ):
                        position(fix, tx.onset)
                if data_only:
                    continue
                parts = (
                    listen_dmr.voice_calls(
                        decoded, dmr_rows, tx, privacy, defer_until_store=cut.first
                    )
                    if tx.mode == "dmr"
                    else [(call, {}) for call in decoded]
                )
                for call, metadata in parts:
                    if call.encrypted:
                        metadata = {
                            k: v
                            for k, v in metadata.items()
                            if k not in ("protection", "key_source", "default_key")
                        }
                    if not database:
                        metadata = {
                            k: v for k, v in metadata.items() if k in FIELDS or k == "_link_run"
                        }
                    if database and call.voice_runs:
                        # Unlike audio duration, these boundaries use the recording clock.
                        origin = cut.first / cut.rate
                        metadata["voice_runs"] = [
                            [origin + start / fs, origin + end / fs]
                            for start, end in call.voice_runs
                        ]
                    when = start_utc + timedelta(seconds=call.sample / fs)
                    status = "audio"
                    if call.encrypted:
                        status = "encrypted-skip"
                        metadata["sample_offset"] = cut.first + round(call.sample * cut.rate / fs)
                        diagnostics.log("skip", "Encrypted")
                    with diagnostics.phase("encode"):
                        file = _encode(folder, call, when, hz, tx.mode, codec, len(calls))
                    if file:
                        target = work / file
                        if database:
                            # Stable even if the process dies after linking the MP3
                            # but before the SQLite transaction commits.
                            with (folder / file).open("rb") as audio:
                                audio_digest = hashlib.file_digest(audio, "sha256").hexdigest()
                            token = hashlib.sha256(
                                repr(
                                    (
                                        listen_store.identity(cut.recording()),
                                        cut.first,
                                        cut.stop,
                                        hz,
                                        when,
                                        tx.mode,
                                        call.slot,
                                        audio_digest,
                                    )
                                ).encode()
                            ).hexdigest()[:20]
                            target = target.with_name(
                                f"{when:%Y%m%dT%H%M%S%f}Z_{hz}_{tx.mode}_{token}.{codec}"
                            )
                        else:
                            suffix = 0
                            while target.exists() or (work.parent / target.name).exists():
                                suffix += 1
                                target = target.with_name(f"{Path(file).stem}_{suffix}.{codec}")
                        (folder / file).chmod(0o600)
                        (folder / file).rename(target)
                        file = target.name
                    signal = iq[call.sample : min(tx.stop, call.sample + round(call.seconds * fs))]
                    power = analogue.mean_power(signal)
                    if analogue_mode:
                        details.update(
                            level_db=round(10 * np.log10(max(power, 1e-15)), 2),
                            sample_offset=cut.first + round(call.sample * cut.rate / fs),
                        )
                    else:
                        details.update(
                            time_basis=call.basis,
                            time_window_s=(tx.stop - tx.onset) / fs
                            if call.basis in ("elapsed", "range")
                            else None,
                        )
                    calls.append(
                        {
                            **details,
                            "utc": when.isoformat(),
                            "onset_utc": (start_utc + timedelta(seconds=tx.onset / fs))
                            .isoformat(timespec="microseconds")
                            .replace("+00:00", "Z"),
                            "seconds": call.seconds,
                            "frequency_hz": hz,
                            "dbfs": round(10 * np.log10(max(power, 1e-15)), 2),
                            "mhz": f"{hz / 1e6:.6f}",
                            "mode": MODES.get(tx.mode, tx.mode),
                            "status": status,
                            "receiver": _csv_text(cut.receiver),
                            "recording": _csv_text(cut.data.name),
                            **metadata,
                            **(
                                {"protection": call.protection}
                                if call.protection
                                and not call.encrypted
                                and "protection" not in metadata
                                else {}
                            ),
                            **(
                                {"key_source": call.key_source}
                                if call.key_source
                                and not call.encrypted
                                and "key_source" not in metadata
                                else {}
                            ),
                            "headers": call.headers,
                            "slot": call.slot,
                            "code": call.code,
                            "destination": call.talkgroup,
                            "source": call.source,
                            "encrypted": call.encrypted,
                            **(
                                {
                                    "event_index": listen_store.call_index(
                                        call.source, call.talkgroup
                                    )
                                }
                                if call.encrypted and database
                                else {}
                            ),
                            **({"burst": call.burst} if tx.mode == "dmr" and database else {}),
                            "file": file,
                        }
                    )
        except (ValueError, wave.Error, EOFError, FileNotFoundError) as error:
            diagnostics.failure(error)
            # Drop partial results from this decoder run. Its diagnostics may contain speech data.
            for row in calls[nc:]:
                if row["file"]:
                    (work / row["file"]).unlink(missing_ok=True)
            del calls[nc:]
            del positions[np_before:]
            if data_only:
                # An unsuccessful enrichment must leave the old checkpoint intact.
                raise ValueError("data replay failed") from None
            batch.retry.append(tx.first)
            calls.append(
                {
                    "utc": (start_utc + timedelta(seconds=tx.onset / fs)).isoformat(),
                    "seconds": (tx.stop - tx.onset) / fs,
                    "frequency_hz": hz,
                    "mhz": f"{hz / 1e6:.6f}",
                    "mode": MODES.get(tx.mode, tx.mode),
                    "status": "failed",
                    "receiver": _csv_text(cut.receiver),
                    "recording": _csv_text(cut.data.name),
                    "encrypted": None,
                    "file": "",
                }
            )
    # Keep original burst levels and audio file numbering. Harvest stages WAVs
    # and still needs the individual bursts until it has pruned observations.
    if codec != "wav" and any("_link_run" in row for row in calls):
        parts = listen_dmr.summarise_headers([("calls", row) for row in calls], cut.rate)
        batch.calls = [row for _, row in parts]
    return batch


def _assign(batch: Batch, cut: Cut, *, keep: bool) -> None:
    """Give each result of a stream to the file that holds its first sample."""
    if len(cut.files) == 1:
        return
    for name in ("calls", "positions", "messages", "observations"):
        for row in getattr(batch, name):
            number, begin = cut.place(row)
            file = cut.files[number]
            if "sample_offset" in row:
                row["sample_offset"] += file.first - cut.first - begin
            if "voice_runs" in row:
                shift = (file.first - cut.first - begin) / cut.rate
                row["voice_runs"] = [[a + shift, b + shift] for a, b in row["voice_runs"]]
            if "recording" in row:
                row["recording"] = _csv_text(file.data.name)
            if keep:
                row["_file"] = number


STATE = ".listen.jsonl"
REPORTS = ("calls.jsonl", "calls.csv", "positions.jsonl", "positions.geojson")


def _resume(out: Path) -> dict[str, Batch]:
    if not (out / STATE).is_file():
        if any((out / name).exists() for name in REPORTS):
            raise ValueError("existing reports have no listen checkpoint")
        return {}
    batches = {}
    with (out / STATE).open() as stream:
        for line in stream:
            key, calls, positions, retry, *files = json.loads(line)
            batches[key] = Batch(calls, positions, retry, files=files[0] if files else [])
    return batches


def _publish(work: Path, out: Path, batches: dict[str, Batch]) -> None:
    # Commit the audio and compact checkpoint first. A new run can rebuild
    # all four public views if interrupted between their individual renames.
    for file in work.iterdir():
        if file.suffix in (".mp3", ".aac"):
            file.chmod(0o600)
            os.link(file, out / file.name)
            file.unlink()
    with (work / STATE).open("w") as stream:
        for key, batch in batches.items():
            print(
                json.dumps(
                    [key, batch.calls, batch.positions, batch.retry]
                    + ([batch.files] if batch.files else []),
                    allow_nan=False,
                ),
                file=stream,
            )
    (work / STATE).chmod(0o600)
    (work / STATE).replace(out / STATE)
    calls = [row for batch in batches.values() for row in batch.calls]
    positions = [row for batch in batches.values() for row in batch.positions]
    for name, rows in (("calls", calls), ("positions", positions)):
        rows.sort(key=lambda row: (row["utc"], row["frequency_hz"]))
        with (work / f"{name}.jsonl").open("w") as stream:
            for row in rows:
                print(json.dumps(row, allow_nan=False), file=stream)
    with (work / "calls.csv").open("w", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=FIELDS)
        writer.writeheader()
        writer.writerows(calls)
    features = [
        {
            "type": "Feature",
            "geometry": {"type": "Point", "coordinates": [fix["longitude"], fix["latitude"]]},
            "properties": {
                k: fix[k]
                for k in ("utc", "frequency_hz", "format", "time_basis", "time_window_s")
                if k in fix
            },
        }
        for fix in positions
    ]
    (work / "positions.geojson").write_text(
        json.dumps({"type": "FeatureCollection", "features": features}, allow_nan=False)
    )
    for name in REPORTS:
        (work / name).chmod(0o600)
        (work / name).replace(out / name)


class _CutSelection(TypedDict, total=False):
    channel_rate: int
    minimum_width: int
    whole_band: bool


def listen(
    folder: Folder,
    paths: Sequence[Path],
    out: Path,
    frequencies: Sequence[int],
    mode: str,
    codec: str,
    after: datetime | None,
    before: datetime | None,
    decoder: Decoder | None = None,
    *,
    database: Path | None = None,
    save_data: bool = False,
    content: Content | None = None,
) -> tuple[int, int, int, int]:
    if mode in _LISTEN_DATA_MODES and not save_data:
        kind = "picture" if mode in OFFLINE_PICTURE_READERS else "packet"
        raise ValueError(f"{kind} mode needs --save-data and --database")
    if save_data and database is None:
        raise ValueError("--save-data needs --database")
    if mode in OFFLINE_AVIATION:
        listen_air_cli.require(mode)
    if mode in OFFLINE_DECODERS:
        from airsweeper import listen_bundled

        listen_bundled.require(mode)
    if database is not None and codec != "mp3":
        raise ValueError("database output needs MP3")
    if min(frequencies) <= 0 or (after and before and after >= before):
        raise ValueError("use positive frequencies and an increasing time interval")
    mode = _canonical(mode)
    workers = min(4, os.process_cpu_count() or 1)
    saved = skipped = positions = failed = 0
    with (
        workspace(out.resolve()) as work,
        ThreadPoolExecutor(workers) as pool,
        ExitStack() as stack,
    ):
        if mode not in _LISTEN_DATA_MODES and mode != "aprs":
            voice = Dsd.program(mode)
            for program in (
                (voice, "ffmpeg")
                if decoder is None and mode not in analogue.PROFILES
                else ("ffmpeg",)
            ):
                if not decoder_programs.find(program):
                    diagnostics.log("skip", "MissingTool")
                    raise ValueError(f"{program} is required for voice export")
        store = None
        if database is not None:
            store = stack.enter_context(
                listen_store.run(database, {"mode": mode, "save_data": save_data})
            )
            db, _ident = store
            db.execute(
                "CREATE TABLE IF NOT EXISTS listen_inputs(stamp TEXT PRIMARY KEY,checkpoint TEXT)"
            )
            batches = {
                k: Batch(**json.loads(row))
                for k, row in db.execute("SELECT key,batch FROM progress")
            }
        else:
            batches = _resume(out)
        reader_revision = _reader_revision(mode) if store else None
        published = False
        unreadable: set[Cut] = set()

        def completed(key: str) -> bool:
            old = batches.get(key)
            return bool(
                old
                and not old.retry
                and (old.data_saved or not save_data)
                and all(not v.get("file") or (out / v["file"]).is_file() for v in old.calls)
            )

        streams = {name: key for key, batch in batches.items() for name in batch.files}

        def outdone(files: list[str]) -> bool:
            # Another file of an earlier stream is gone. What is left would say less.
            key = streams.get(files[0], "")
            return completed(key) and set(files) < set(batches[key].files)

        def held(cuts: Sequence[Cut]) -> dict[Cut, object]:
            """Keep such files apart from new ones, or the stream would count their results twice."""
            marks: dict[Cut, list[str]] = {cut: [] for cut in cuts}
            for hz in sorted(set(frequencies)):
                names = {cut: _window(cut, hz, mode, codec) for cut in cuts}
                present = set(names.values())
                for cut, name in names.items():
                    key = streams.get(name, "")
                    gone = completed(key) and not present.issuperset(batches[key].files)
                    marks[cut].append(key if gone else "")
            return dict(marks)

        def fault(key: str, batch: Batch | None = None) -> None:
            # An unreadable folder has neither a frequency nor a time, so its
            # failure belongs in the checkpoint, never in the calls table.
            if batch is None:
                if batches.pop(key, None) is not None and store:
                    with store[0] as connection:
                        connection.execute("DELETE FROM progress WHERE key=?", (key,))
            else:
                batches[key] = batch
                if store:
                    with store[0] as connection:
                        connection.execute(
                            "INSERT OR REPLACE INTO progress VALUES (?,?)",
                            (key, json.dumps(vars(batch), allow_nan=False)),
                        )

        def header(path: Path, ok: bool) -> None:
            nonlocal failed
            key = "header:" + hashlib.sha256(os.fsencode(path)).hexdigest()
            if ok:
                fault(key)
                return
            with diagnostics.operation(None, diagnostics.token()) as active:
                if active:
                    active.error = "DamagedInput"
                diagnostics.log("skip", "DamagedInput")
            failed += 1
            fault(
                key,
                Batch(
                    calls=[
                        {
                            "utc": "",
                            "frequency_hz": None,
                            "status": "failed",
                            "recording": _csv_text(path.name),
                            "file": "",
                        }
                    ]
                ),
            )

        # A narrow voice slice must never hide a wider packet recording.
        selection: _CutSelection = {
            "channel_rate": 0
            if mode == "iridium"
            else (LISTEN_DEVICES[mode][1] if mode in LISTEN_DEVICES else analogue.rate(mode))
        }
        if mode == "iridium":
            selection["whole_band"] = True
        elif mode in LISTEN_DEVICES:
            selection["minimum_width"] = LISTEN_DEVICES[mode][1] // 2
        for cut, wanted in find(
            folder,
            paths,
            sorted(set(frequencies)),
            after,
            before,
            report=header,
            unreadable=unreadable,
            held=held,
            required_width=analogue.PROFILES["broadcast-fm"][0]
            if mode in ("broadcast-fm", "rds")
            else 0,
            **selection,
        ):
            with diagnostics.operation(None, diagnostics.token()) as active, telemetry.queued():
                pending = wanted
                # Keep a read failure separate from a partially decoded channel.
                # A replacement file gets a new fingerprint but clears the old fault.
                faults, *others = (
                    {
                        hz: "input:"
                        + hashlib.sha256(
                            repr((file.data, file.start, hz, mode, codec)).encode()
                        ).hexdigest()
                        for hz in wanted
                    }
                    for file in cut.files
                )
                mended = [key for other in others for key in other.values()]
                try:
                    keys = {
                        hz: _checkpoint(
                            cut,
                            hz,
                            mode,
                            codec,
                            batches,
                            out if store else None,
                            content,
                            reader_revision=reader_revision,
                        )
                        for hz in wanted
                    }
                    if store:
                        stamps = keys.copy()
                        # Without --save-data, keep an older completed read of this input.
                        # APRS revision eight also supersedes retained older windows.
                        # Do not alias a new revision: a later --save-data must reread it.
                        previous_revisions = (
                            (7, 6, 5, 4, None)
                            if mode == "aprs" and reader_revision == 8
                            else (None,)
                        )
                        legacy = (
                            {
                                hz: tuple(
                                    _checkpoint(
                                        cut,
                                        hz,
                                        mode,
                                        codec,
                                        batches,
                                        out,
                                        content,
                                        reader_revision=revision,
                                    )
                                    for revision in previous_revisions
                                )
                                for hz in wanted
                            }
                            if reader_revision is not None and not save_data
                            else {}
                        )
                        for hz, stamp in stamps.items():
                            cached = (
                                store[0]
                                .execute(
                                    "SELECT checkpoint FROM listen_inputs WHERE stamp=?", (stamp,)
                                )
                                .fetchone()
                            )
                            key = keys[hz] = cached[0] if cached else stamp
                            old = batches.get(key)
                            if old and any(
                                v.get("file") and not (out / v["file"]).is_file() for v in old.calls
                            ):
                                batches.pop(key)
                            if not completed(key):
                                for prior_stamp in legacy.get(hz, ()):
                                    previous = (
                                        store[0]
                                        .execute(
                                            "SELECT checkpoint FROM listen_inputs WHERE stamp=?",
                                            (prior_stamp,),
                                        )
                                        .fetchone()
                                    )
                                    if previous and completed(previous[0]):
                                        keys[hz] = previous[0]
                                        break
                    windows = {
                        hz: [_window(file, hz, mode, codec) for file in cut.files] for hz in wanted
                    }
                    pending = [
                        hz
                        for hz, key in keys.items()
                        if (
                            key not in batches
                            or batches[key].retry
                            or (save_data and not batches[key].data_saved)
                        )
                        and not outdone(windows[hz])
                    ]
                    if not pending:
                        diagnostics.log("skip", "AlreadyDone")
                        for key in (*faults.values(), *mended):
                            fault(key)
                        continue
                    with diagnostics.phase("cut"):
                        output_rate = (
                            cut.rate
                            if mode == "iridium"
                            else (
                                LISTEN_DEVICES[mode][1]
                                if mode in LISTEN_DEVICES
                                else analogue.rate(mode)
                            )
                        )
                        fft_workers = max(1, workers - 1)
                        if mode == "iridium":
                            files = [extract_band(cut, work)]
                        elif mode == "tetra-bsch":
                            files = extract(
                                cut, pending, work, fft_workers, passband_hz=TETRA_PASSBAND_HZ
                            )
                        elif output_rate != RATE:
                            files = extract(cut, pending, work, fft_workers, output_rate)
                        else:
                            files = extract(cut, pending, work, fft_workers)
                    if store:
                        # Archiving may change the target inode and mtime. Hash the
                        # already extracted channel, never reread the wide recording.
                        needed = []
                        inputs = []
                        for hz, path in zip(pending, files, strict=True):
                            stamp = stamps[hz]
                            if stamp != _checkpoint(
                                cut,
                                hz,
                                mode,
                                codec,
                                batches,
                                out,
                                content,
                                reader_revision=reader_revision,
                            ):
                                raise ValueError("recording changed during extraction")
                            with path.open("rb") as channel:
                                digest = hashlib.file_digest(channel, "sha256").hexdigest()
                            prefix, settings, _ = stamp.rsplit(":", 2)
                            key = keys[hz] = (
                                prefix
                                + ":"
                                + hashlib.sha256((settings + digest).encode()).hexdigest()
                            )
                            if not completed(key) and any(
                                completed(
                                    prefix
                                    + ":"
                                    + hashlib.sha256((old_settings + digest).encode()).hexdigest()
                                )
                                for _, old_settings, _ in (
                                    prior.rsplit(":", 2) for prior in legacy.get(hz, ())
                                )
                            ):
                                path.unlink()
                                fault(faults[hz])
                                continue
                            with store[0] as db:
                                db.execute(
                                    "INSERT OR REPLACE INTO listen_inputs VALUES (?,?)",
                                    (stamp, key),
                                )
                            if completed(key):
                                path.unlink()
                                fault(faults[hz])
                                continue
                            needed.append(hz)
                            inputs.append(path)
                        pending, files = needed, inputs
                        if not pending:
                            continue
                except (OSError, ValueError, EOFError, zstd.ZstdError) as error:
                    # An output or scratch failure is fatal for the whole export.
                    if isinstance(error, OSError) and (
                        error.errno in (errno.ENOSPC, errno.EDQUOT)
                        or (
                            error.filename
                            and Path(error.filename) not in {file.data for file in cut.files}
                        )
                    ):
                        raise
                    if active:
                        active.error = error
                    diagnostics.log("skip", "DamagedInput")
                    unreadable.add(cut)
                    if len(cut.files) > 1:
                        continue  # find gives the same files again, one at a time
                    for hz in pending:
                        fault(
                            faults[hz],
                            Batch(
                                calls=[
                                    {
                                        "utc": cut.start.isoformat(),
                                        "frequency_hz": hz,
                                        "mhz": f"{hz / 1e6:.6f}",
                                        "status": "failed",
                                        "recording": _csv_text(cut.data.name),
                                        "receiver": _csv_text(cut.receiver),
                                        "file": "",
                                    }
                                ]
                            ),
                        )
                    failed += len(pending)
                    if not store:
                        _publish(work, out, batches)
                    published = True
                    continue
                if active:
                    active.seconds = (
                        files[0].stat().st_size / np.dtype(np.complex64).itemsize / output_rate
                    )
                jobs = [
                    pool.submit(
                        _worker,
                        diagnostics.token(),
                        cut,
                        hz,
                        path,
                        mode,
                        codec,
                        decoder or Dsd(),
                        batches.get(keys[hz]),
                        save_data and keys[hz] in batches and not batches[keys[hz]].data_saved,
                        store is not None,
                        content,
                    )
                    for hz, path in zip(pending, files, strict=True)
                ]
                for hz, job, path in zip(pending, jobs, files, strict=True):
                    batch = job.result()
                    if save_data and mode == "nfm" and path.stat().st_size:
                        from airsweeper.listen import calling, tones

                        channel = np.memmap(path, dtype=np.complex64, mode="r")
                        batch.messages.extend(tones.messages(channel, cut, hz))
                        batch.messages.extend(calling.messages(channel, cut, hz))
                        del channel
                    path.unlink()
                    _assign(batch, cut, keep=store is not None)
                    positions += len(batch.positions)
                    saved += sum(row["status"] == "audio" for row in batch.calls)
                    skipped += sum(row["status"] == "encrypted-skip" for row in batch.calls)
                    failed += len(batch.retry)
                    if batch.retry and active:
                        active.error = "ExitCode"
                        active.reported = True
                    if old := batches.get(keys[hz]):
                        batch.calls.extend(row for row in old.calls if row["status"] != "failed")
                        if save_data or not store:
                            batch.positions.extend(old.positions)
                    batch.data_saved = save_data
                    batches[keys[hz]] = batch
                    batch.files = windows[hz]
                    streams.update(dict.fromkeys(batch.files, keys[hz]))
                    if not store and not batch.retry:
                        alone = [
                            key
                            for key, old in batches.items()
                            if old.files and set(old.files) < set(batch.files)
                        ]
                        if len(cut.files) > 1:
                            # Reports from before this field only have each file's own key.
                            alone += [
                                _checkpoint(
                                    replace(file, then=()), hz, mode, codec, batches, None, content
                                )
                                for file in cut.files
                            ]
                        for key in alone:
                            batches.pop(key, None)
                with diagnostics.phase("write"):
                    if store:
                        for file in (*work.glob("*.mp3"), *work.glob("*.ppm"), *work.glob("*.png")):
                            file.chmod(0o600)
                            try:
                                os.link(file, out / file.name)
                            except FileExistsError:
                                existing = out / file.name
                                if (
                                    existing.is_symlink()
                                    or not existing.is_file()
                                    or existing.read_bytes() != file.read_bytes()
                                ):
                                    raise ValueError("conflicting media at output path") from None
                            file.unlink()
                        for hz in pending:
                            key = keys[hz]
                            b = batches[key]
                            # A stream takes the place of each of its files read on its own.
                            prefixes = tuple(f"window:{name}:" for name in windows[hz])
                            prior = [k for k in batches if k != key and k.startswith(prefixes)]
                            if b.retry and prior:
                                # An incomplete replacement must leave the last good window intact.
                                batches.pop(key)
                                continue
                            if not save_data:
                                b.positions.clear()
                                b.messages.clear()
                            metadata = [file.recording() for file in cut.files]
                            listen_store.save_batch(
                                store,
                                out,
                                metadata,
                                keys[hz],
                                vars(b),
                                clear_fault=faults[hz],
                                replaces=prefixes,
                            )
                            for k in prior:
                                batches.pop(k, None)
                            batches.pop(faults[hz], None)
                    else:
                        for key in faults.values():
                            fault(key)
                        _publish(work, out, batches)
                for key in mended:
                    fault(key)
            published = True
        if not published and not store:
            _publish(work, out, batches)
    return saved, skipped, positions, failed
