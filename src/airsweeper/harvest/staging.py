"""A private, restartable cache of SigMF pairs shared by the node's worker processes."""

import fcntl
import hashlib
import json
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from contextlib import contextmanager
from pathlib import Path

from airsweeper.sigmf import read_meta, sync_folder


class StageChanged(ValueError):
    """The source changed or the local readback did not match the copy."""


class StageDiskFloor(OSError):
    """There is not enough unreserved space for this recording."""


def _private(path):
    path.mkdir(mode=0o700, exist_ok=True)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise ValueError("staging needs a private directory")


def _open(path, flags, mode):
    return os.fdopen(os.open(path, flags | os.O_NONBLOCK, 0o600), mode)


def _lock(path):
    lock = _open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, "r+b")
    info = os.fstat(lock.fileno())
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        lock.close()
        raise ValueError("unexpected staging lock")
    return lock


def _try(lock, mode):
    try:
        fcntl.flock(lock, mode | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    return True


@contextmanager
def _gate(cache):
    # Never hold this lock while reading the source, copying or waiting for a reader.
    with _lock(cache / "gate") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


@contextmanager
def _pin(cache, folder, mode):
    with _gate(cache):
        _private(folder)
        lock = _lock(folder / "lock")
        try:
            held = _try(lock, mode)
        except BaseException:
            lock.close()
            raise
    with lock:
        yield lock if held else None


@contextmanager
def _slot(cache, count, speculative):
    while True:
        with _gate(cache):
            for i in range(count):
                lock = _lock(cache / f"copy-{i}")
                try:
                    if _try(lock, fcntl.LOCK_EX):
                        lock.truncate(0)
                        break
                except BaseException:
                    lock.close()
                    raise
                lock.close()
            else:
                lock = None
        if lock is not None:
            with lock:
                yield lock
            return
        if speculative:
            yield None
            return
        time.sleep(0.05)


def _remove(folder):
    try:
        info = folder.lstat()
    except FileNotFoundError:
        return
    # Only remove plain files in a private, flat cache folder. Never follow links.
    if (
        not stat.S_ISDIR(info.st_mode)
        or info.st_dev != folder.parent.lstat().st_dev
        or info.st_uid != os.geteuid()
        or info.st_mode & 0o077
    ):
        raise ValueError("unexpected staging directory")
    paths = list(folder.iterdir())
    for path in paths:
        entry = path.lstat()
        if not stat.S_ISREG(entry.st_mode) or entry.st_nlink != 1 or entry.st_dev != info.st_dev:
            raise ValueError("unexpected staging file")
    for path in paths:
        path.unlink()
    folder.rmdir()


def _reserve(cache, folder, slot, floor, size):
    with _gate(cache):
        # Count whole outstanding reservations, even if some bytes have already been
        # written. This can defer a copy, but cannot give the same free bytes away twice.
        own = os.fstat(slot.fileno())
        for path in cache.glob("copy-*"):
            if os.path.samestat(path.lstat(), own):
                continue
            with _lock(path) as other:
                if not _try(other, fcntl.LOCK_EX):
                    floor += int(other.read() or b"0")
        for victim in cache.iterdir():
            if shutil.disk_usage(cache).free >= floor + size:
                break
            if victim == folder or not re.fullmatch(r"[0-9a-f]{64}", victim.name):
                continue
            info = victim.lstat()
            if (
                not stat.S_ISDIR(info.st_mode)
                or info.st_uid != os.geteuid()
                or info.st_mode & 0o077
            ):
                continue
            try:
                with _lock(victim / "lock") as pin:
                    if _try(pin, fcntl.LOCK_EX):
                        _remove(victim / "partial")
                        _remove(victim / "pair")
                        (victim / "lock").unlink()
                        victim.rmdir()
            except OSError, ValueError:
                continue  # An uncertain entry is not reclaimable.
        if shutil.disk_usage(cache).free < floor + size:
            raise StageDiskFloor("staging disk floor")
        slot.write(str(size).encode())
        slot.flush()


def _stamp(info):
    if not stat.S_ISREG(info.st_mode):
        raise StageChanged("expected a regular recording file")
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _local_hash(path, step):
    digest = hashlib.sha512()
    with _open(path, os.O_RDONLY | os.O_NOFOLLOW, "rb") as src:
        info = os.fstat(src.fileno())
        before = _stamp(info)
        if info.st_nlink != 1:
            raise StageChanged("unexpected staging link")
        while block := src.read(4 << 20):
            digest.update(block)
            if step is not None:
                step()
        if before != _stamp(os.fstat(src.fileno())):
            raise StageChanged("staging changed during verification")
        return digest.hexdigest()


def _copy(source, target, stamp, step):
    digest = hashlib.sha512()
    with (
        _open(source, os.O_RDONLY, "rb") as src,
        _open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, "wb") as out,
    ):
        if _stamp(os.fstat(src.fileno())) != stamp:
            raise StageChanged("recording changed before staging")
        remaining = stamp[2]
        while remaining:
            block = src.read(min(remaining, 4 << 20))
            if not block:
                raise StageChanged("short recording copy")
            if out.write(block) != len(block):
                raise StageChanged("short staging write")
            digest.update(block)
            remaining -= len(block)
            if step is not None:
                step()
        if _stamp(os.fstat(src.fileno())) != stamp:
            raise StageChanged("recording changed during staging")
        out.flush()
        os.utime(out.fileno(), ns=(stamp[3], stamp[3]))
        os.fsync(out.fileno())
    if _local_hash(target, step) != digest.hexdigest():
        raise StageChanged("staging readback mismatch")
    return digest.hexdigest()


def _ready(pair, sources, stamps, step):
    try:
        digests = json.loads((pair / ".verified").read_bytes())
        return all(
            (pair / path.name).stat().st_mtime_ns == stamp[3]
            and (pair / path.name).stat().st_size == stamp[2]
            and _local_hash(pair / path.name, step) == digests[path.name]
            for path, stamp in zip(sources, stamps, strict=True)
        )
    except OSError, KeyError, TypeError, ValueError:
        return False


def _unchanged(sources, stamps):
    if tuple(_stamp(path.stat()) for path in sources) != stamps:
        raise StageChanged("recording changed during staging")


def _fill(cache, folder, slot, floor, sources, stamps, step):
    pair, partial = folder / "pair", folder / "partial"
    _remove(partial)  # A killed copier may have left a draft, but never a reusable pair.
    _remove(pair)
    block = os.statvfs(cache).f_frsize
    size = (4 + sum((stamp[2] + block - 1) // block for stamp in stamps)) * block
    _reserve(cache, folder, slot, floor, size)
    _private(partial)
    try:
        digests = {
            path.name: _copy(path, partial / path.name, stamp, step)
            for path, stamp in zip(sources, stamps, strict=True)
        }
        info = json.loads((partial / sources[0].name).read_bytes())["global"]
        expected = info.get("core:sha512")
        if expected is not None and expected != digests[sources[1].name]:
            raise StageChanged("dataset digest mismatch")
        _unchanged(sources, stamps)
        with _open(partial / ".verified", os.O_WRONLY | os.O_CREAT | os.O_EXCL, "wb") as out:
            out.write(json.dumps(digests).encode())
            out.flush()
            os.fsync(out.fileno())
        sync_folder(partial)
        partial.rename(pair)
        sync_folder(folder)
    finally:
        _remove(partial)


@contextmanager
def acquire(cfg, source: Path, *, speculative=False, step: Callable[[], None] | None = None):
    """Pin a verified pair; report completed copy and verification blocks, not waits."""
    base = Path(cfg["stage_dir"])
    _private(base)
    cache = base / "recordings-v1"
    _private(cache)
    sidecar = _stamp(source.stat())
    meta = read_meta(source, sequential=True)
    data = source.parent / meta.file
    sources = (source, data)
    if source.name in (".verified", data.name) or any(
        path.resolve().is_relative_to(cache.resolve()) for path in sources
    ):
        raise StageChanged("staging must be separate from the source")
    stamps = (sidecar, _stamp(data.stat()))
    if (
        meta.removed
        or not stamps[1][2]
        or (not data.name.endswith(".zst") and stamps[1][2] != meta.samples * meta.sample_bytes)
    ):
        raise StageChanged("recording size does not match metadata")
    _unchanged(sources, stamps)
    key = hashlib.sha256(repr((sources, stamps)).encode()).hexdigest()
    folder = cache / key
    pair = folder / "pair"
    while True:
        with _pin(cache, folder, fcntl.LOCK_SH) as pin:
            if pin is not None and _ready(pair, sources, stamps, step):
                _unchanged(sources, stamps)
                yield pair / source.name
                return
        with _pin(cache, folder, fcntl.LOCK_EX) as pin:
            if pin is not None:
                if not _ready(pair, sources, stamps, step):
                    with _slot(cache, cfg["copy_slots"], speculative) as slot:
                        if slot is None:
                            yield None
                            return
                        _fill(
                            cache,
                            folder,
                            slot,
                            cfg.get("stage_floor_bytes", cfg["floor_bytes"]),
                            sources,
                            stamps,
                            step,
                        )
                # flock conversion may drop the old lock before getting the new one.
                # The gate excludes every other opener and evictor during the change.
                with _gate(cache):
                    fcntl.flock(pin, fcntl.LOCK_SH)
                _unchanged(sources, stamps)
                yield pair / source.name
                return
        if speculative:
            yield None
            return
        time.sleep(0.05)


class ReadAhead:
    """Run at most one disposable look-ahead copy outside the lease heartbeat."""

    def __init__(self, cfg, lock):
        self.cfg = {
            key: cfg[key]
            for key in ("stage_dir", "stage_floor_bytes", "floor_bytes", "copy_slots")
            if key in cfg
        }
        self.lock = lock
        self.timeout = cfg.get("timeout_seconds", 3600)
        self.proc = None
        self.ordinal = None
        self.deadline = 0
        self.next_probe = 0

    def ready(self, now):
        if self.proc is not None:
            code = self.proc.poll()
            if code is None:
                if now >= self.deadline:
                    self.proc.kill()
                return False
            if code == 2:  # No free copy slot or another copier held this recording.
                self.ordinal = None
            self.proc = None
        if now < self.next_probe:
            return False
        self.next_probe = now + 1
        return True

    def start(self, ordinal, source, now):
        if ordinal == self.ordinal:
            return
        self.ordinal = ordinal
        try:
            with tempfile.TemporaryFile(mode="w+t") as request:
                json.dump([self.cfg, source, self.timeout], request)
                request.seek(0)
                self.proc = subprocess.Popen(
                    [sys.executable, "-BsP", "-m", __name__],
                    stdin=request,
                    pass_fds=(self.lock.fileno(),),
                )
                self.deadline = now + self.timeout
        except OSError:
            pass  # The ordinary worker will stage on demand.

    def cancel(self):
        self.ordinal = None
        if self.proc is not None and self.proc.poll() is None:
            self.proc.kill()

    def close(self):
        self.cancel()
        if self.proc is not None:
            self.proc.wait(timeout=10)


if __name__ == "__main__":
    try:
        cfg, source, timeout = json.load(sys.stdin)
        # Bound the helper even if its supervisor dies during a storage read.
        signal.setitimer(signal.ITIMER_REAL, timeout)
        with acquire(cfg, Path(source), speculative=True) as local:
            sys.exit(2 if local is None else 0)
    except Exception:  # noqa: BLE001 - speculative work is retried on demand, without logging paths
        sys.exit(1)
