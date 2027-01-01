"""Repeat receive-only dwells and deliver verified SigMF pairs, description last."""

from __future__ import annotations

import argparse
import fcntl
import json
import math
import os
import shutil
import signal
import sys
from collections.abc import Generator, Iterator, Sequence
from concurrent.futures import Future, ThreadPoolExecutor, wait
from contextlib import closing, contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from tempfile import NamedTemporaryFile, mkdtemp
from threading import Event, Lock

import numpy as np

from airsweeper import continuous_parts, sigmf, sources, telemetry
from airsweeper.config import Config, Radio, load
from airsweeper.sources.base import RadioInfo, SourceError
from airsweeper.sources.recording_session import RecordingSession
from airsweeper.sources.session import IQChunk, SessionConfig, SourceSession, applied_config
from airsweeper.storage import GB, Folder, lacks_room


@dataclass(frozen=True)
class Dwell:
    """One frequency and the time to spend there on each pass."""

    hz: int
    seconds: float

    def samples(self, radio: Radio) -> int:
        return round(self.seconds * radio.rate_hz)

    def budget(self, radio: Radio) -> int:
        # Complex float32 staging plus worst-case zstd expansion, both sidecars
        # and a frame offset per second. All active radios reserve together.
        return self.samples(radio) * 17 + 98304 + math.ceil(self.seconds) * 128


class _LostWatch(SourceError):
    """Only a failed read on an already configured receiver is recoverable."""


class _TimedStream(Iterator[IQChunk]):
    """End at the requested sample, not at an arbitrary device block boundary."""

    def __init__(self, stream: SourceSession, config: SessionConfig, samples: int, info: RadioInfo):
        self.native_info = info
        self.stream = stream
        self.config = applied_config(stream, config)
        self.remaining = samples
        self.clipped = 0
        self.lost: int | None = 0
        self.first = 0

    def __next__(self) -> IQChunk:
        try:
            chunk = next(self.stream)
        except SourceError, StopIteration:
            self.lost = None
            raise _LostWatch from None
        if chunk.config != self.config or chunk.discarded:
            raise SourceError("unexpected receiver setting or discard")
        iq = chunk.iq[: self.remaining]
        if not iq.size or chunk.first != self.first:
            self.lost = chunk.first - self.first if iq.size and chunk.first > self.first else None
            raise _LostWatch
        self.first = chunk.first + iq.size
        self.remaining -= iq.size
        self.clipped += int(np.count_nonzero(np.abs(iq.view(np.float32)) >= 0.985))
        return replace(chunk, iq=iq)

    def stop(self) -> None:
        self.stream.stop()

    def retune(self, centre_hz: int) -> None:
        raise SourceError("fixed dwell")

    def set_gain(self, gain: float) -> None:
        raise SourceError("fixed dwell")


class _Health:
    """Whole-process readings, independent of tuning and receiver identity."""

    def __init__(self) -> None:
        self.lock = Lock()
        self.lost = self.clipped = self.rejected = self.unknown = 0

    def report(self, stream: _TimedStream, *, rejected: bool) -> None:
        with self.lock:
            self.rejected += int(rejected)
            if stream.lost is None:
                self.unknown += 1
            else:
                self.lost += stream.lost
            self.clipped += stream.clipped
            telemetry.update(
                lost_samples=None if self.unknown else self.lost,
                loss_unknown=self.unknown,
                rejected_watches=self.rejected,
                clipped_values=self.clipped,
            )
            lost = "unknown" if stream.lost is None else str(stream.lost)
            print(
                f"lost_samples={lost} clipped_values={stream.clipped} rejected_watches={self.rejected}",
                flush=True,
            )


def _capture(folder: Path, radio: Radio, watch: Dwell, stop: Event, health: _Health) -> None:
    config = SessionConfig(watch.hz, radio.rate_hz, float(radio.gain), recording_buffer=True)
    with closing(sources.open_source(radio)) as source:
        info = source.describe()
        stream = _TimedStream(source.start(config), config, watch.samples(radio), info)
        clip = RecordingSession(
            stream,
            config,
            epoch=datetime.now(UTC),
            synthetic=radio.driver == "synthetic",
            label=radio.label,
            pre_trigger_s=0,
        )
        try:
            clip.start_recording(folder)
            part, fd = clip.active_part()
            marked = continuous_parts.mark(part, fd)
            # RecordingSession closes its writer on a failed read. Pin the
            # original inode so even a spool without attributes can retire it.
            pinned = os.dup(fd)
            try:
                while stream.remaining:
                    if stop.is_set():
                        continuous_parts.finish(part, pinned, marked, interrupted=True)
                        return
                    next(clip)
            except _LostWatch:
                continuous_parts.finish(part, pinned, marked, interrupted=True)
                health.report(stream, rejected=True)
                return
            finally:
                os.close(pinned)
            stream.stop()
            continuous_parts.finish(part, fd, marked, interrupted=False)
            meta = clip.stop_recording()
            if meta is None:
                raise SourceError("empty dwell")
            _claim(sigmf.meta_path(folder, meta.name), folder / meta.file)
        finally:
            clip.abort()
        health.report(stream, rejected=False)


class _Share(Folder):
    @property
    def recordings(self) -> Path:
        return self.root


def _identity(path: Path) -> list[int]:
    info = path.lstat()
    if not path.is_file() or path.is_symlink():
        raise ValueError("expected a regular recording file")
    return [info.st_dev, info.st_ino, info.st_size, info.st_ctime_ns]


def _receipt(sidecar: Path) -> Path:
    return sidecar.parent.parent / (sidecar.stem + ".receipt")


def _claim(sidecar: Path, raw: Path, packed: Path | None = None) -> None:
    # A directory marker alone cannot establish ownership of a recording.
    # Keep receipts outside the recordings folder and switch them atomically.
    receipt = _receipt(sidecar)
    identities = {p.name: _identity(p) for p in (sidecar, raw)}
    if packed is not None:
        identities[packed.name] = _identity(packed)
    with NamedTemporaryFile(dir=receipt.parent, mode="w", delete=False) as draft:
        json.dump(identities, draft)
        draft.flush()
        os.fsync(draft.fileno())
    Path(draft.name).replace(receipt)
    sigmf.sync_folder(receipt.parent)


def _check_owned(sidecar: Path, *files: Path) -> None:
    receipt = _receipt(sidecar)
    if not receipt.is_file() or receipt.is_symlink():
        raise ValueError("refusing to adopt an unrelated recording")
    owned = json.loads(receipt.read_bytes())
    if not isinstance(owned, dict) or any(owned.get(p.name) != _identity(p) for p in files):
        raise ValueError("recording changed in spool")


def _publish(source: Path, target: Path, digest: str) -> None:
    # No cross-device rename and no overwrite. A crash after linking samples
    # leaves a reusable file, never a reader-visible incomplete description.
    if not target.exists():
        with NamedTemporaryFile(dir=target.parent, prefix=".incoming-") as draft:
            with source.open("rb") as handle:
                shutil.copyfileobj(handle, draft, 1024 * 1024)
            draft.flush()
            os.fsync(draft.fileno())
            if sigmf.file_sha512(Path(draft.name)) != digest:
                raise OSError("copy failed verification")
            os.link(draft.name, target)
    if target.is_symlink() or sigmf.file_sha512(target) != digest:
        raise OSError("conflicting destination file")
    sigmf.sync_folder(target.parent)


def _retire(sidecar: Path, data: Path, description: str, digest: str) -> None:
    # An unlink by the original name could remove a replacement between the
    # check and the unlink. Move into a private directory first and check the
    # actual files we moved. Leave any mismatch for inspection, never clean it up.
    identities = [_identity(p) for p in (sidecar, data)]
    _check_owned(sidecar, data, sidecar)
    retired = Path(mkdtemp(dir=sidecar.parent, prefix=".retiring-"))
    for path in (sidecar, data):
        path.rename(retired / path.name)
    sigmf.sync_folder(sidecar.parent)
    for path, before, expected in zip(
        (sidecar, data), identities, (description, digest), strict=True
    ):
        moved = retired / path.name
        # Rename changes ctime. Compare device, inode, size and exact bytes.
        if _identity(moved)[:3] != before[:3] or sigmf.file_sha512(moved) != expected:
            raise ValueError("changed source preserved in retirement folder")
    (retired / sidecar.name).unlink()
    (retired / data.name).unlink()
    retired.rmdir()
    _receipt(sidecar).unlink()


class _Space:
    """Admit local writes together, without holding a lock during capture or delivery."""

    def __init__(self, local: Folder, config: Config):
        self.local = local
        self.config = config
        self.lock = Lock()
        self.reserved = 0
        self.copying = 0

    @contextmanager
    def reserve(self, size: int, *, copy: bool = False) -> Generator[str | None]:
        # A destination on the same device shares free bytes but not the
        # recordings limit. Never inspect the destination under this lock.
        with self.lock:
            wanted = self.reserved + size
            reason = None
            if not copy:
                # Folder.used can lose an entry between listing and stat
                # when the other writer renames a draft or retires a pair.
                for _ in range(3):
                    try:
                        reason = lacks_room(self.local, self.config, wanted)
                        break
                    except FileNotFoundError:
                        if not self.local.recordings.is_dir():
                            raise
                        reason = "recordings changed during space check"
            if (self.copying or (copy and size)) and (
                self.local.free() - wanted - self.copying < self.config.storage.reserve_gb * GB
            ):
                reason = "insufficient free space during handoff"
            if not reason:
                if copy:
                    self.copying += size
                else:
                    self.reserved += size
        try:
            yield reason
        finally:
            if not reason:
                with self.lock:
                    if copy:
                        self.copying -= size
                    else:
                        self.reserved -= size


def _deliver(
    sidecar: Path, meta: sigmf.Meta, share: Folder, space: _Space
) -> tuple[str, str] | None:
    data = sidecar.parent / meta.file
    target = share.recordings / data.name
    ready = share.recordings / sidecar.name
    opened = share.recordings.stat()
    if share.recordings.samefile(sidecar.parent):
        raise ValueError("the destination cannot be the recording spool")
    if ready.exists() and not target.exists():
        raise OSError("description already present without samples")
    wanted = sum(p.stat().st_size for p in (data, sidecar) if not (share.root / p.name).exists())
    if wanted and lacks_room(share, space.config, wanted):
        return None
    same_disk = opened.st_dev == sidecar.stat().st_dev
    with space.reserve(wanted if same_disk else 0, copy=True) as reason:
        if reason:
            return None
        return _transfer(sidecar, data, target, ready, opened)


def _transfer(
    sidecar: Path, data: Path, target: Path, ready: Path, opened: os.stat_result
) -> tuple[str, str]:
    digest = json.loads(sidecar.read_bytes())["global"].get("core:sha512")
    if sigmf.file_sha512(data) != digest:
        raise ValueError("local recording failed verification")
    description = sigmf.file_sha512(sidecar)
    _check_owned(sidecar, data, sidecar)
    _publish(data, target, digest)
    if not os.path.samestat(opened, target.parent.stat()):
        raise OSError("destination changed during transfer")
    _check_owned(sidecar, data, sidecar)
    _publish(sidecar, ready, description)
    if not os.path.samestat(opened, ready.parent.stat()):
        raise OSError("destination changed during transfer")
    # Only retire our own spool copy after both durable destination links.
    if target.is_symlink() or sigmf.file_sha512(target) != digest:
        raise OSError("destination samples changed during publication")
    return description, digest


def _drain(space: _Space, share: Folder, pending: list[Path]) -> None:
    folder = space.local.recordings
    available = True
    for sidecar in pending:
        meta = sigmf.read_meta(sidecar)
        if (
            sidecar.is_symlink()
            or (folder / meta.file).is_symlink()
            or meta.file != meta.name + (".sigmf-data.zst" if meta.frames else ".sigmf-data")
        ):
            raise ValueError("unexpected recording in spool")
        raw = folder / f"{meta.name}.sigmf-data"
        if not meta.frames:
            _check_owned(sidecar, sidecar, raw)
            raw_size = raw.stat().st_size
            with space.reserve(math.ceil(raw_size * 1.1) + 65536) as reason:
                if reason:
                    continue
                # Archive links the packed file before switching the description.
                # Preserve an interrupted draft rather than overwriting or trusting it.
                packed = folder / f"{meta.file}.zst"
                if packed.exists():
                    with NamedTemporaryFile(
                        dir=folder, prefix=".interrupted-", delete=False
                    ) as draft:
                        packed.replace(draft.name)
                    sigmf.sync_folder(folder)
                sigmf.archive(folder, meta, 0, lossless=True)
            meta = sigmf.read_meta(sidecar)
        data = folder / meta.file
        if raw.exists():
            # After a crash between archive and receipt publication the original
            # raw identity still binds the packed pair to this capture. The
            # staging verifier compares every frame before releasing the raw.
            _check_owned(sidecar, raw)
            _claim(sidecar, raw, data)
            sigmf.finish_staging(folder, meta, keep_raw=False)
        _check_owned(sidecar, sidecar, data)
        if available:
            try:
                verified = _deliver(sidecar, meta, share, space)
            except OSError:
                verified = None
            if verified:
                _retire(sidecar, data, *verified)
            else:
                available = False
                print("handoff unavailable; keeping local recordings", file=sys.stderr)


def _settings(config: Config, watches: Sequence[Dwell]) -> list[Radio]:
    radios = []
    if not config.radios or not watches:
        raise ValueError("supply at least one radio and one frequency")
    for size in (config.storage.reserve_gb, config.storage.limit_gb):
        if not 0 <= size < math.inf:
            raise ValueError("invalid storage limit")
    for radio in config.radios:
        if radio.driver not in {"synthetic", "airspy"} or (
            radio.driver == "synthetic" and radio.bias_t
        ):
            raise ValueError("use synthetic or Airspy")
        if (
            len(radio.label) > 128
            or not 1000 <= radio.rate_hz <= 1_000_000_000
            or isinstance(radio.gain, str)
            or not math.isfinite(radio.gain)
        ):
            raise ValueError("set rate_hz and numeric gain on each radio")
        if any(
            not 0 < w.hz < 2**32 or not 0 < w.seconds <= 86400 or w.samples(radio) < 1
            for w in watches
        ):
            raise ValueError("invalid frequency or dwell time")
        if radio.driver == "airspy":
            radio = replace(radio, bias_t=bool(radio.bias_t))
        else:
            radio = replace(radio, serial=radio.label, bias_t=None)
        radios.append(radio)
    return radios


def run(
    data: Path,
    destination: Path,
    config: Config,
    watches: Sequence[Dwell],
    stop: Event,
    *,
    passes: int | None = None,
    temperature_file: Path | None = None,
) -> int:
    """On stop, send only completed dwells. Return 1 for blocked finite runs."""
    radios = _settings(config, watches)
    local = Folder(data / "continuous")
    share = _Share(destination)
    local.root.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (
        (local.root / "recorder.lock").open("a") as lock,
        ThreadPoolExecutor(len(radios) + 1) as pool,
    ):
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if local.root.is_symlink() or local.recordings.is_symlink():
            raise ValueError("the spool must not be a symbolic link")
        local.recordings.mkdir(mode=0o700, exist_ok=True)
        marker = local.root / "spool-v1"
        if not marker.is_file():
            if any(local.recordings.iterdir()):
                raise ValueError("refusing to adopt existing recordings")
            marker.touch(exist_ok=False)
            sigmf.sync_folder(local.root)
        if destination.absolute() == local.recordings.absolute():
            raise ValueError("the destination cannot be the recording spool")
        continuous_parts.recover(local.recordings)
        health = _Health()
        space = _Space(local, config)

        delivery: Future[None] | None = None

        def handoff(*, flush: bool = False) -> int:
            # Snapshot only between rounds, after every capture has written
            # its receipt. One outstanding job, with the backlog on disk.
            nonlocal delivery
            if delivery and (flush or delivery.done()):
                delivery.result()
                delivery = None
            pending = sorted(local.recordings.glob("*.sigmf-meta"))
            if delivery is None and pending:
                delivery = pool.submit(_drain, space, share, pending)
                if flush:
                    delivery.result()
                    delivery = None
                    pending = list(local.recordings.glob("*.sigmf-meta"))
            free = local.free()
            telemetry.update(free_bytes=free, files_waiting=len(pending))
            print(f"free_bytes={free} files_waiting={len(pending)}", flush=True)
            return len(pending)

        if passes == 0:
            return int(bool(handoff(flush=True)))
        handoff()
        turn = 0
        while not stop.is_set() and (passes is None or turn < passes * len(watches)):
            rejected_before = health.rejected
            jobs = [(r, watches[(turn + i) % len(watches)]) for i, r in enumerate(radios)]
            needed = sum(w.budget(r) for r, w in jobs)
            with space.reserve(needed) as reason:
                if not reason:
                    telemetry.update(paused=0)
                    tasks = [
                        pool.submit(_capture, local.recordings, radio, watch, stop, health)
                        for radio, watch in jobs
                    ]
                    # Keep every radio's reservation until its siblings finish,
                    # even if one reports a failure.
                    wait(tasks)
                    for task in tasks:
                        task.result()
                    turn += 1
            if reason:
                # Let the worker reclaim space without competing with new
                # reservations. Retry even a finite pass if it now fits.
                telemetry.update(paused=1)
                print(reason, file=sys.stderr)
                handoff(flush=True)
                if lacks_room(local, config, needed):
                    if passes is not None:
                        return 1
                    if stop.wait(5):
                        break
                continue
            handoff()
            if temperature_file is not None:
                try:
                    temperature = int(temperature_file.read_text("ascii")) / 1000
                except OSError, ValueError, OverflowError:
                    print("temperature unavailable", file=sys.stderr)
                else:
                    telemetry.update(temperature_c=temperature)
                    print(f"temperature_c={temperature:g}", flush=True)
            if passes is None and health.rejected > rejected_before:
                # A permanently failing receiver must not spin through opens.
                stop.wait(1)
        waiting = handoff(flush=True)
        return int(bool(waiting or health.rejected) and passes is not None)


def main(argv: Sequence[str] | None = None) -> int:
    """Run until SIGINT or SIGTERM unless a pass count is given."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--data",
        required=True,
        type=Path,
        help="local folder containing config.toml ([[radio]] synthetic or airspy, numeric gain and rate_hz, [storage] limits for both folders)",
    )
    parser.add_argument(
        "--destination",
        required=True,
        type=Path,
        help="existing shared folder supporting hard links and directory sync",
    )
    parser.add_argument(
        "--watch", required=True, nargs=2, action="append", metavar=("HZ", "SECONDS")
    )
    parser.add_argument(
        "--passes", type=int, help="passes per radio, 0 to retry pending transfers only"
    )
    parser.add_argument(
        "--temperature-file", type=Path, help="optional thermal sensor in millidegrees Celsius"
    )
    args = parser.parse_args(argv)
    if args.passes is not None and args.passes < 0:
        parser.error("passes cannot be negative")
    stop = Event()

    def request_stop(*_: object) -> None:
        stop.set()

    previous = {s: signal.signal(s, request_stop) for s in (signal.SIGINT, signal.SIGTERM)}
    try:
        telemetry.init("radio-recorder", source=__file__)
        watches = [Dwell(int(hz), float(seconds)) for hz, seconds in args.watch]
        return run(
            args.data,
            args.destination,
            load(args.data / "config.toml"),
            watches,
            stop,
            passes=args.passes,
            temperature_file=args.temperature_file,
        )
    except (ValueError, SourceError, sigmf.RecordingError, OSError) as error:
        print(error, file=sys.stderr)
        return 1
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)
        telemetry.shutdown()


if __name__ == "__main__":
    sys.exit(main())
