"""Optional distributed harvest. One process supervisor per private node spool."""

import argparse
import fcntl
import hashlib
import importlib
import itertools
import json
import os
import re
import shutil
import signal
import stat
import struct
import subprocess
import sys
import tempfile
import time
import zipfile
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import asdict, dataclass, field
from pathlib import Path

from airsweeper import dmr_keyring, job_snapshots, listen_search, telemetry

from . import bundles, discovery, leases, pass_exchange, pass_queue, progress, recording, reporting
from .staging import ReadAhead


def settings(path, *, reference=False):
    cfg = json.loads(path.read_bytes())
    if not isinstance(cfg, dict):
        raise leases.PlanError("node settings must be a JSON object")
    paths = ("spool", "plan", "results", "dsn_file")
    if reference or cfg.get("reference_plan") or cfg.get("reference_results"):
        paths += ("reference_plan", "reference_results")
    minimums = {
        "workers": 1,
        "budget_mib": 1,
        "threads": 1,
        "copy_slots": 1,
        "lease_seconds": 5,
        "floor_bytes": 0,
        "result_floor_bytes": 0,
    }
    for key in ("node", "release", *paths, *minimums):
        if key not in cfg:
            raise leases.PlanError(f"missing node setting: {key}")
    leases.node_name(cfg["node"])
    if not isinstance(cfg["release"], str) or not cfg["release"]:
        raise leases.PlanError("release must be a non-empty string")
    for key in paths:
        if not isinstance(cfg[key], str) or not Path(cfg[key]).is_absolute():
            raise leases.PlanError(f"{key} must be an absolute path")
    if "stage_dir" in cfg:
        path = cfg["stage_dir"]
        if not isinstance(path, str) or not Path(path).is_absolute() or ".." in Path(path).parts:
            raise leases.PlanError("stage_dir must be an absolute path without parent traversal")
        if cfg.get("input"):
            raise leases.PlanError("stage_dir and input cannot be used together")
    elif {"stage_read_ahead", "stage_floor_bytes"} & cfg.keys():
        raise leases.PlanError("staging limits need stage_dir")
    if type(cfg.get("stage_read_ahead", True)) is not bool:
        raise leases.PlanError("stage_read_ahead must be a boolean")
    for key, minimum in {**minimums, "reserve_bytes": 0, "stage_floor_bytes": 0}.items():
        value = cfg.get(key, 0)
        if type(value) is not int or value < minimum:
            raise leases.PlanError(f"{key} must be an integer of at least {minimum}")
    if cfg["workers"] > 64:
        raise leases.PlanError("workers must be at most 64")
    for key in ("timeout_seconds", "idle_seconds"):
        if key in cfg and (type(cfg[key]) not in (int, float) or not cfg[key] > 0):
            raise leases.PlanError(f"{key} must be positive")
    return cfg


def connect(cfg):
    driver = importlib.import_module("psycopg")
    return driver.connect(
        listen_search.private(Path(cfg["dsn_file"])),
        autocommit=True,
        connect_timeout=4,
        keepalives_idle=5,
        keepalives_interval=2,
        keepalives_count=3,
        tcp_user_timeout=12000,
    )


@dataclass
class Child:
    root: Path
    proc: subprocess.Popen
    slot: int
    paused: bool = False
    began: float = field(default_factory=time.monotonic)
    frozen: float = 0
    oom: int = 0
    last: float = field(default_factory=time.monotonic)
    tick: float = 0
    windows: int = 0
    waiting: pass_queue.Sample | None = None

    def observe_helper(self, sample: pass_queue.Sample | None):
        # The first sample is only a baseline: it can predate this wait.
        previous, self.waiting = self.waiting, sample
        if (
            previous is not None
            and sample is not None
            and sample.part == previous.part
            and sample.generation == previous.generation
            and sample.tick > previous.tick
            and sample.age is not None
            and sample.age >= 0
        ):
            self.last = max(self.last, time.monotonic() - sample.age)

    def read_clock(self):
        with suppress(FileNotFoundError):
            data = (self.root / "clock").read_bytes()
            if len(data) == 16:
                tick, windows = struct.unpack("dd", data)
                if 0 <= windows < 2**53 and windows.is_integer():
                    self.windows = int(windows)
                return tick
        return None

    def stalled(self, cfg):
        tick = self.read_clock()
        if tick is not None and tick != self.tick:
            self.last = time.monotonic()
            self.tick = tick
        return time.monotonic() - self.last > cfg.get(
            "idle_seconds", 1500
        ) or time.monotonic() - self.began > cfg.get("timeout_seconds", 3600)

    def snapshot(self, now):
        idle = max(0.0, (self.frozen if self.paused else now) - self.last)
        if self.paused and (tick := self.read_clock()) is not None and tick != self.tick:
            # Count progress since the preceding poll without moving the stall clock.
            idle = 0.0
        return {
            "slot": self.slot,
            "windows": self.windows,
            "idle_seconds": idle,
            "waiting_for_publication": (self.root / "result/manifest.json").exists()
            and not (self.root / "receipt.json").exists(),
        }

    def signal(self, sig):
        with suppress(ProcessLookupError):
            os.killpg(self.proc.pid, sig)


def start(root, slot, lock):
    oom = memory_kills()
    proc = subprocess.Popen(
        [sys.executable, "-BsP", "-m", "airsweeper.harvest.recording", str(root)],
        pass_fds=(lock.fileno(),),
        start_new_session=True,
    )
    return Child(root, proc, slot, oom=oom)


def setup(cfg, plan, entry, lease, slot, spool):
    suffix = (
        f"-pass-{lease.part}-{lease.generation}" if isinstance(lease, pass_queue.Helper) else ""
    )
    root = spool / f"{lease.ordinal}-{lease.attempt}{suffix}"
    root.mkdir(mode=0o700)
    target = Path(cfg["results"]) / plan / str(lease.ordinal) / str(lease.attempt)
    progress.write(root / "input.jsonl", entry)
    progress.write(
        root / "attempt.json",
        {
            "settings": cfg,
            "slot": slot,
            "lease": asdict(lease),
            "target": str(target),
            "coordinate": cfg.get("_passes", False) and not cfg.get("processor"),
        },
    )
    return root


def _verify_accepted(cfg, plan, name, deadline):
    """One isolated reader, never the supervisor's connection or transaction."""
    with connect(cfg) as pg:
        spool = Path(cfg["spool"]) / plan
        if isinstance(name, list):
            # A sweep carries the ordinals in use when the supervisor sent it.
            clean_marks(pg, plan, spool, name, cfg, deadline=deadline)
            return True
        with _spool_fd(spool) as base:
            return _clean_attempt(pg, plan, cfg, base, name, deadline=deadline)


def _reader_main():
    try:
        cfg, plan, name, deadline = json.load(sys.stdin)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            sys.exit(1)
        # Bound the reader even if its supervisor dies during a filesystem read.
        signal.setitimer(signal.ITIMER_REAL, remaining)
        verified = _verify_accepted(cfg, plan, name, deadline)
    except Exception as error:  # noqa: BLE001 - never expose connection or filesystem details
        sys.exit("Publication verification failed: " + type(error).__name__)
    # A normal refusal already logged the retained size. Only an abrupt exit
    # needs the supervisor to report it instead.
    sys.exit(0 if verified else 2)


def _launch_reader(cfg, plan, name, deadline, lock):
    # No pipe to fill, no credentials on the command line and no inherited DB
    # sockets. The inherited node lock excludes a second supervisor on restart.
    with tempfile.TemporaryFile(mode="w+t", dir=Path(cfg["spool"]) / plan) as request:
        json.dump([cfg, plan, name, deadline], request)
        request.seek(0)
        return subprocess.Popen(
            [
                sys.executable,
                "-BsP",
                "-c",
                "from airsweeper.harvest.cluster import _reader_main; _reader_main()",
            ],
            stdin=request,
            pass_fds=(lock.fileno(),),
            start_new_session=True,
        )


class Readbacks:
    """A completed decoder lends its slot to verification, without a pending queue."""

    def __init__(self, cfg, plan, lock):
        self.cfg = cfg
        self.plan = plan
        self.lock = lock
        self.jobs = {}
        self.next_cleanup = time.monotonic()

    def __len__(self):
        return len(self.jobs)

    def sweep(self, active):
        # A retry may need to read the share. It borrows one idle slot, never
        # queues behind a reader and is bounded by the same deadline.
        if (
            not self.jobs
            and len(active) < self.cfg["workers"]
            and time.monotonic() >= self.next_cleanup
        ):
            self.next_cleanup = time.monotonic() + 60
            self.submit(tuple(lease.ordinal for lease in active))

    def _retain(self, name):
        if isinstance(name, tuple):
            print("Retained unfinished journal sweep", file=sys.stderr)
            return
        with _spool_fd(Path(self.cfg["spool"]) / self.plan) as base:
            _clean_attempt(None, self.plan, self.cfg, base, name, retain=True)

    def submit(self, name):
        if name in self.jobs or len(self) >= self.cfg["workers"]:
            self._retain(name)
            return
        deadline = time.monotonic() + min(
            120, self.cfg.get("timeout_seconds", 3600), self.cfg.get("idle_seconds", 1500)
        )
        try:
            proc = _launch_reader(self.cfg, self.plan, name, deadline, self.lock)
        except OSError:
            self._retain(name)
        else:
            self.jobs[name] = proc, deadline

    def poll(self):
        for name, (proc, deadline) in list(self.jobs.items()):
            if proc.poll() is None:
                if time.monotonic() >= deadline:
                    proc.kill()
                continue  # Never wait on the heartbeat path, even after SIGKILL.
            del self.jobs[name]
            if isinstance(name, tuple):
                self.next_cleanup = time.monotonic() + 60
            if proc.returncode not in (0, 2):
                self._retain(name)

    def close(self):
        for proc, _ in self.jobs.values():
            proc.kill()
        end = time.monotonic() + 10
        for proc, _ in self.jobs.values():
            proc.wait(timeout=max(0, end - time.monotonic()))
        self.poll()


def reconcile(pg, plan, cfg, root, lease, readers=None):
    if not cfg.get("spool"):
        return False
    spool = Path(cfg["spool"]) / plan
    if root != spool / f"{lease.ordinal}-{lease.attempt}":
        raise leases.PlanError("attempt outside configured spool")
    with _spool_fd(spool) as base, _directory(base, root.name) as fd:
        try:
            receipt = _json_file(fd, "receipt.json")
        except FileNotFoundError:
            return False
    if "scan" in receipt:
        accepted = discovery.complete(pg, plan, cfg, lease, receipt["scan"])
        root.rename(root.with_suffix(".scanned" if accepted else ".stale"))
        return True
    if leases.recover(
        pg,
        plan,
        cfg["node"],
        lease.ordinal,
        lease.attempt,
        receipt["digest"],
        fetched=receipt.get("fetched", 0),
        published=receipt.get("published", 0),
    ):
        suffix = ".accepted"
    else:
        suffix = ".stale"
    name = root.with_suffix(suffix).name
    with _spool_fd(spool) as base:
        os.rename(root.name, name, src_dir_fd=base, dst_dir_fd=base)
        if suffix == ".accepted" and readers is not None:
            readers.submit(name)
        else:
            _clean_attempt(pg, plan, cfg, base, name, retain=True)
    return True


def recovery(pg, plan, cfg, spool, lock, active, readers=None):
    """Resume publication after supervisor death, including a lost commit response."""
    for path in sorted(spool.glob("*/attempt.json")):
        root = path.parent
        if root.suffix:
            continue
        spec = progress.read(path)
        if "part" in spec["lease"]:
            helper = pass_queue.Helper(**spec["lease"])
            if helper not in active:
                _finish_helper(pg, plan, cfg, helper, root)
            continue
        lease = leases.Lease(**spec["lease"])
        if lease in active:
            continue
        if len(active) + len(readers or ()) >= cfg["workers"]:
            return False
        if reconcile(pg, plan, cfg, root, lease, readers):
            continue
        if (root / "result/manifest.json").exists():
            if not leases.heartbeat(pg, plan, cfg, [lease]):
                root.rename(root.with_suffix(".stale"))
                continue
            active[lease] = start(root, spec["slot"], lock)
        else:
            leases.finish(pg, plan, cfg["node"], lease.ordinal, lease.attempt, stopped=True)
            root.rename(root.with_suffix(".interrupted"))
    return True


def reap(child):
    child.signal(signal.SIGKILL)
    child.proc.wait(timeout=10)


def freeze(child, paused):
    if child.paused == paused:
        return
    if child.paused:
        child.began += time.monotonic() - child.frozen
        child.last += time.monotonic() - child.frozen
    else:
        child.frozen = time.monotonic()
    child.paused = paused
    child.signal(signal.SIGSTOP if paused else signal.SIGCONT)


def memory_kills():
    """Use the cgroup v2 OOM counter to distinguish an operator kill from a memory kill."""
    try:
        group = Path("/proc/self/cgroup").read_text().split("0::")[1].splitlines()[0]
        base = Path("/sys/fs/cgroup")
        events = base / group.lstrip("/") / "memory.events"
        if not events.exists():
            events = base / "memory.events"
        return int(dict(line.split() for line in events.read_text().splitlines())["oom_kill"])
    except OSError, KeyError, IndexError, ValueError:
        return 0


@contextmanager
def _directory(parent, name):
    fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    try:
        yield fd
    finally:
        os.close(fd)


@contextmanager
def _spool_fd(spool):
    # Never resolve links, even in a parent of the configured spool.
    if not spool.is_absolute() or ".." in spool.parts:
        raise leases.PlanError("unexpected spool path")
    with ExitStack() as stack:
        fd = None
        for part in spool.parts:
            fd = stack.enter_context(_directory(fd, part))
        yield fd


@contextmanager
def _existing_lock(parent, name):
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(name, flags, dir_fd=parent)) as lock:
        info = os.fstat(lock.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise OSError("unexpected lock")
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


# Only the supervisor's envelopes and the decoder's disposable SQLite work.
# An unexpected file (including a receipt, manifest or media) protects the tree.
_WORK = re.compile(
    r"(?:attempt\.json|input\.jsonl|clock|error\.json|request\.json|answer\.json|result/harvest\.db(?:-wal|-shm|-journal)?|"
    r"result/\.unfinished/(?:[a-f0-9]{64}/){1,2}(?:settings\.json|windows\.db(?:-wal|-shm|-journal)?))"
)
_DIR = re.compile(r"result(?:/(?:marks|checks|audio|\.unfinished(?:/[a-f0-9]{64}){0,2}))?")


_STORE_LOCKS = {"harvest.lock", ".harvest.db.open"}
_PUBLISHED = re.compile(r"[a-f0-9]{64}\.(?:mp3|ppm|png)")
_STAGE = re.compile(r"result/\.unfinished/(?:[a-f0-9]{64}/){1,2}audio")
_PCM = re.compile(r"[a-f0-9]{64}\.wav")


# Refuse the whole tree instead of holding an unbounded inventory or acting
# on a partial listing. The counter is shared across all subdirectories.
_MAX_ENTRIES = 65_536


def _entries(fd, counter):
    with os.scandir(fd) as entries:
        for entry in entries:
            if next(counter) >= _MAX_ENTRIES:
                raise ValueError
            yield entry.name


def _inventory(fd, prefix, device, *, sealed=False, verified=None, counter=None):
    if os.fstat(fd).st_dev != device:
        raise ValueError
    inventory = {}
    if counter is None:
        counter = itertools.count()
    for name in _entries(fd, counter):
        info = os.stat(name, dir_fd=fd, follow_symlinks=False)
        path = prefix + name
        if info.st_dev != device:
            raise ValueError
        staged = verified is not None and _STAGE.fullmatch(prefix.removesuffix("/"))
        media = (prefix == "result/audio/" or staged) and _PUBLISHED.fullmatch(name)
        if media and verified is not None:
            # Match both journal links to the same accepted media, not just
            # to a plausible filename. WAV fragments are never published.
            other = verified.get(name)
            if (
                not other
                or not os.path.samestat(info, other)
                or info.st_mtime_ns != other.st_mtime_ns
                or info.st_size != other.st_size
            ):
                raise ValueError
        if stat.S_ISDIR(info.st_mode) and (
            _DIR.fullmatch(path) or (verified is not None and _STAGE.fullmatch(path))
        ):
            with _directory(fd, name) as child:
                inventory[name] = _inventory(
                    child, path + "/", device, sealed=sealed, verified=verified, counter=counter
                )
        elif (
            stat.S_ISREG(info.st_mode)
            and (info.st_nlink == 1 or media)
            and (
                _WORK.fullmatch(path)
                or (prefix == "result/" and name in _STORE_LOCKS and not info.st_size)
                or (staged and _PCM.fullmatch(name))
                or (media and (sealed or verified is not None))
                or (sealed and path in {"receipt.json", "result/manifest.json"})
            )
        ):
            inventory[name] = info
        else:
            raise ValueError
    return inventory


def _discard(fd, inventory, preview):
    # Only unlink the exact inventory. Never recursively remove an unchecked tree.
    size = 0
    for name, item in inventory.items():
        if isinstance(item, dict):
            with _directory(fd, name) as child:
                size += _discard(child, item, preview)
            if not preview:
                os.rmdir(name, dir_fd=fd)
        else:
            current = os.stat(name, dir_fd=fd, follow_symlinks=False)
            # Another name in this inventory may already have been unlinked.
            if (
                not os.path.samestat(current, item)
                or current.st_mtime_ns != item.st_mtime_ns
                or current.st_size != item.st_size
            ):
                raise ValueError
            size += item.st_size
            if not preview:
                os.unlink(name, dir_fd=fd)
    return size


def _json_file(fd, name):
    with os.fdopen(os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)) as src:
        info = os.fstat(src.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError
        data = json.load(src)
        if not isinstance(data, dict):
            raise leases.PlanError("invalid attempt data")
        return data


def _snapshot(inventory):
    # Reading back a file may advance atime even when the bytes did not change.
    return {
        name: _snapshot(item)
        if isinstance(item, dict)
        else (
            item.st_dev,
            item.st_ino,
            item.st_ctime_ns,
            item.st_mtime_ns,
            item.st_size,
        )
        for name, item in inventory.items()
    }


def _hashes(fd, inventory, prefix=""):
    # Verify via directory descriptors: a link in either tree must never redirect readback.
    for name, item in inventory.items():
        if isinstance(item, dict):
            with _directory(fd, name) as child:
                yield from _hashes(child, item, prefix + name + "/")
        else:
            flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
            with os.fdopen(os.open(name, flags, dir_fd=fd), "rb") as source:
                if not os.path.samestat(os.fstat(source.fileno()), item):
                    raise ValueError
                digest = hashlib.file_digest(source, "sha256").hexdigest()
                if os.fstat(source.fileno()).st_ctime_ns != item.st_ctime_ns:
                    raise ValueError
                yield prefix + name, digest


def _readback(cfg, plan, ordinal, attempt, row, fd, inventory, sealed):
    artifact, digest, node = row
    if not isinstance(artifact, int) or artifact < 1 or not digest:
        raise ValueError
    if sealed:
        if (
            artifact != attempt
            or node != cfg["node"]
            or _json_file(fd, "receipt.json")["digest"] != digest
        ):
            raise ValueError
    elif artifact == attempt:
        raise ValueError
    target = Path(cfg["results"]) / plan / str(ordinal) / str(artifact)
    with _spool_fd(target) as published:
        expected = _json_file(published, "manifest.json")["files"]
        if (
            not isinstance(expected, dict)
            or "harvest.db" not in expected
            or "manifest.json" in expected
        ):
            raise ValueError
        # Unlike call audio, pictures are named for their bytes, not for the event.
        if any(
            key.startswith("audio/")
            and key.endswith((".ppm", ".png"))
            and key != f"audio/{value}{key[-4:]}"
            for key, value in expected.items()
        ):
            raise ValueError
        expected["manifest.json"] = digest
        if sealed:
            with _directory(fd, "result") as local:
                if os.path.samestat(os.fstat(local), os.fstat(published)):
                    raise ValueError
                files = {k: v for k, v in inventory["result"].items() if k not in _STORE_LOCKS}
                if dict(_hashes(local, files)) != expected:
                    raise ValueError
        remote = _inventory(published, "result/", os.fstat(published).st_dev, sealed=True)
        if dict(_hashes(published, remote)) != expected:
            raise ValueError
        with _spool_fd(target) as current:
            if not os.path.samestat(os.fstat(current), os.fstat(published)):
                raise ValueError
            if _snapshot(
                _inventory(current, "result/", os.fstat(current).st_dev, sealed=True)
            ) != _snapshot(remote):
                raise ValueError
        return expected


def _discard_passes(pg, plan, cfg, ordinal, attempt):
    """Only after accepted readback, under the recording lock and row fence."""
    if not pg.execute("SELECT to_regclass('radio.harvest_pass')").fetchone()[0]:
        return
    rows = pg.execute(
        """DELETE FROM radio.harvest_pass WHERE plan=%s AND ordinal=%s AND parent<=%s
             RETURNING artifact,part,generation,digest""",
        (plan, ordinal, attempt),
    ).fetchall()
    rows = [row for row in rows if row[3] is not None]
    if not rows:
        return
    target = Path(cfg["results"]) / plan / str(ordinal)
    with _spool_fd(target) as parent, _directory(parent, ".passes") as fd:
        for artifact, part, generation, digest in rows:
            name = f"{artifact}-{part}-{generation}.zip"
            try:
                info = os.stat(name, dir_fd=fd, follow_symlinks=False)
            except FileNotFoundError:
                continue
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ValueError("invalid private pass")
            inventory = {name: info}
            if dict(_hashes(fd, inventory)) != {name: digest}:
                raise ValueError("private pass changed")
            _discard(fd, inventory, False)


def _journal_audio(fd, device):
    try:
        with _directory(fd, "audio") as audio:
            return _inventory(audio, "result/audio/", device, sealed=True)
    except FileNotFoundError:
        return {}


def _clean_tree(
    pg, plan, ordinal, parent, name, attempt, preview, cfg, journal=None, deadline=None
):
    with _directory(parent, name) as fd, ExitStack() as locks:
        prefix = "result/" if attempt is None else ""
        device = os.fstat(parent).st_dev
        sealed = name.endswith(".accepted")
        if attempt is not None:
            spec = _json_file(fd, "attempt.json")
            lease = spec["lease"]
            if not isinstance(lease, dict) or (lease.get("ordinal"), lease.get("attempt")) != (
                ordinal,
                attempt,
            ):
                raise ValueError
        if not pg.autocommit or pg.info.transaction_status != 0:
            raise ValueError
        verified = (_journal_audio(fd, device) or None) if attempt is None else None
        inventory = _inventory(fd, prefix, device, sealed=sealed, verified=verified)
        if attempt is not None and "result" in inventory:
            result = locks.enter_context(_directory(fd, "result"))
            for lock in _STORE_LOCKS.intersection(inventory["result"]):
                locks.enter_context(_existing_lock(result, lock))
        # The node lock excludes another supervisor, the journal lock excludes a
        # late writer and the row lock fences a concurrent reject or reclaim.
        with pg.transaction():
            row = pg.execute(
                """SELECT artifact,digest,node FROM radio.harvest_job WHERE plan=%s AND ordinal=%s
                   AND state='done' AND expires IS NULL FOR UPDATE SKIP LOCKED""",
                (plan, ordinal),
            ).fetchone()
            if not row:
                return False
            if attempt is not None:
                _readback(cfg, plan, ordinal, attempt, row, fd, inventory, sealed)
            elif verified:
                # The duplicate attempt may already be gone. Check the top-level
                # links against the exact files in the committed winner instead.
                if row[2] != cfg["node"]:
                    raise ValueError
                with _directory(fd, "audio") as audio:
                    hashes = dict(_hashes(audio, verified, "audio/"))
                expected = _readback(cfg, plan, ordinal, None, row, fd, inventory, False)
                if hashes != {k: v for k, v in expected.items() if k.startswith("audio/")}:
                    raise ValueError
            if not os.path.samestat(
                os.fstat(fd), os.stat(name, dir_fd=parent, follow_symlinks=False)
            ):
                raise ValueError
            if _snapshot(
                _inventory(fd, prefix, device, sealed=sealed, verified=verified)
            ) != _snapshot(inventory):
                raise ValueError
            if deadline is not None and time.monotonic() >= deadline:
                return False
            if sealed and not preview:
                _discard_passes(pg, plan, cfg, ordinal, attempt)
            size = _discard(fd, inventory, preview)
            if not preview:
                os.rmdir(name, dir_fd=parent)
            action = "would-remove" if preview else "removed"
            print(
                f"{action} ordinal={ordinal} bytes={size}",
                file=sys.stdout if preview else sys.stderr,
            )
            if sealed and not preview and "result" in os.listdir(journal):
                try:
                    with _directory(journal, "result") as work:
                        staged = _inventory(
                            work, "result/", device, verified=inventory["result"].get("audio", {})
                        )
                        removed = _discard(work, staged, False)
                        os.rmdir("result", dir_fd=journal)
                        print(f"removed journal ordinal={ordinal} bytes={removed}", file=sys.stderr)
                except ValueError, OSError:
                    print(f"retained protected journal ordinal={ordinal}", file=sys.stderr)
            return True


_ATTEMPT = re.compile(r"([1-9][0-9]{0,9})-([1-9][0-9]{0,18})\.(?:accepted|stale|interrupted)")


def _size(fd, counter):
    total = 0
    for name in _entries(fd, counter):
        info = os.stat(name, dir_fd=fd, follow_symlinks=False)
        if stat.S_ISDIR(info.st_mode) and info.st_dev == os.fstat(fd).st_dev:
            with _directory(fd, name) as child:
                total += _size(child, counter)
        else:
            total += info.st_size
    return total


def _clean_attempt(pg, plan, cfg, base, name, *, preview=False, retain=False, deadline=None):
    match = _ATTEMPT.fullmatch(name)
    if not match:
        raise leases.PlanError("select one attempt from clean-preview")
    ordinal, attempt = map(int, match.groups())
    size = "unknown"
    try:
        with _directory(base, name) as fd:
            size = _size(fd, itertools.count())
        if not preview and not retain:
            with (
                _directory(base, "marks") as marks,
                _directory(marks, str(ordinal)) as journal,
                _existing_lock(journal, "lock"),
            ):
                if _clean_tree(
                    pg, plan, ordinal, base, name, attempt, False, cfg, journal, deadline
                ):
                    return True
    except OSError, ValueError, KeyError, RecursionError:
        pass
    print(
        f"retained ordinal={ordinal} attempt={name} bytes={size}",
        file=sys.stdout if preview else sys.stderr,
    )
    return False


def clean_marks(pg, plan, spool, active, cfg, *, preview=False, deadline=None):
    """Run under the node lock. Leave the lock inode in place for future writers."""
    if not cfg.get("spool") or spool != Path(cfg["spool"]) / plan:
        print("retained work outside configured spool", file=sys.stderr)
        return
    try:
        with _spool_fd(spool) as base:
            busy = {lease if isinstance(lease, int) else lease.ordinal for lease in active}
            _clean_pending(pg, plan, base, busy, preview, cfg, deadline)
    except OSError:
        print("retained inaccessible spool work", file=sys.stderr)


_HELPER = re.compile(
    r"([1-9][0-9]{0,9})-([1-9][0-9]{0,18})-pass-([1-9][0-9]{0,9})-([1-9][0-9]{0,18})"
)


def _helper_files(fd):
    owner = os.fstat(fd)
    if owner.st_uid != os.geteuid() or owner.st_mode & 0o077:
        raise ValueError("unexpected helper owner")
    names = set(os.listdir(fd))
    if names - {
        "input.jsonl",
        "clock",
        "attempt.json",
        "receipt.json",
        "pending.json",
        "error.json",
    }:
        raise ValueError("unexpected helper files")
    if len(names & {"receipt.json", "pending.json"}) != 1 or "attempt.json" not in names:
        raise ValueError("missing helper receipt")
    files = {n: os.stat(n, dir_fd=fd, follow_symlinks=False) for n in names}
    if any(
        not stat.S_ISREG(f.st_mode) or f.st_nlink != 1 or f.st_uid != os.geteuid()
        for f in files.values()
    ):
        raise ValueError("invalid helper files")
    return files


def _helper_spec(fd, plan, cfg):
    spec = _json_file(fd, "attempt.json")
    lease = pass_queue.Helper(**spec["lease"])
    target = Path(cfg["results"]) / plan / str(lease.ordinal) / str(lease.attempt)
    if spec["target"] != str(target) or any(
        spec["settings"][key] != cfg[key] for key in ("node", "release", "spool", "results")
    ):
        raise ValueError("helper ownership changed")
    return lease


def _clean_helper(pg, plan, base, cfg, match, deadline):
    """Retry a refused helper off the heartbeat path. Uncertainty retains both copies."""
    ordinal, attempt, part, generation = map(int, match.groups())
    target = Path(cfg["results"]) / plan / str(ordinal) / str(attempt)
    path = pass_exchange.location(target, attempt, part, generation)
    with _directory(base, match[0]) as local:
        files = _helper_files(local)
        lease = _helper_spec(local, plan, cfg)
        if (lease.ordinal, lease.attempt, lease.part, lease.generation) != (
            ordinal,
            attempt,
            part,
            generation,
        ):
            return
        pending = "pending.json" in files
        receipt = _json_file(local, "pending.json" if pending else "receipt.json")
        digest = receipt["digest"]
        if not re.fullmatch(r"[0-9a-f]{64}", digest):
            return
        with _spool_fd(path.parent) as remote:
            directory = os.fstat(remote)
            info = os.stat(path.name, dir_fd=remote, follow_symlinks=False)
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_nlink != 1
                or directory.st_mode & 0o077
                or info.st_mode & 0o077
                or info.st_uid != directory.st_uid
                or info.st_dev != directory.st_dev
            ):
                return
            if (pending or "inode" in receipt or "device" in receipt) and (
                info.st_dev,
                info.st_ino,
            ) != (receipt["device"], receipt["inode"]):
                return
            flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
            with os.fdopen(os.open(path.name, flags, dir_fd=remote), "rb") as src:
                if (
                    not os.path.samestat(info, os.fstat(src.fileno()))
                    or hashlib.file_digest(src, "sha256").hexdigest() != digest
                ):
                    return
                with zipfile.ZipFile(src) as archive:
                    member = archive.getinfo("identity")
                    if (
                        archive.namelist().count("identity") != 1
                        or member.flag_bits & 1
                        or member.file_size > 4096
                        or member.compress_type != zipfile.ZIP_STORED
                    ):
                        return
                    settings_key, source, bank, _ = json.loads(archive.read(member))
                    if (settings_key, source, bank) != (lease.settings, lease.source, part):
                        return
            # Match the stored artifact, not just current ownership. A later
            # parent can adopt the old digest without moving the archive.
            with pg.transaction():
                if not pass_queue.rejected(pg, plan, cfg, lease, digest):
                    return
                with _spool_fd(path.parent) as current:
                    if _snapshot({"folder": directory}) != _snapshot({"folder": os.fstat(current)}):
                        return
                with _spool_fd(Path(cfg["spool"]) / plan) as current_spool:
                    if not os.path.samestat(os.fstat(base), os.fstat(current_spool)):
                        return
                if not os.path.samestat(
                    os.fstat(local), os.stat(match[0], dir_fd=base, follow_symlinks=False)
                ):
                    return
                if _snapshot(files) != _snapshot(_helper_files(local)):
                    return
                current = os.stat(path.name, dir_fd=remote, follow_symlinks=False)
                if (
                    _snapshot({"file": current}) != _snapshot({"file": info})
                    or current.st_nlink != 1
                ):
                    return
                if deadline is not None and time.monotonic() >= deadline:
                    return
                os.unlink(path.name, dir_fd=remote)
            os.fsync(remote)
            _discard(local, files, False)
            os.rmdir(match[0], dir_fd=base)


def _clean_pending(pg, plan, base, busy, preview, cfg, deadline=None):
    if not preview:
        for name in os.listdir(base):
            if deadline is not None and time.monotonic() >= deadline:
                return
            if (match := _HELPER.fullmatch(name)) and int(match[1]) not in busy:
                try:
                    _clean_helper(pg, plan, base, cfg, match, deadline)
                except OSError, ValueError, TypeError, KeyError, zipfile.BadZipFile:
                    print(f"retained protected helper ordinal={match[1]}", file=sys.stderr)
    if "marks" not in os.listdir(base):
        return
    with _directory(base, "marks") as marks:
        for name in os.listdir(marks):
            if deadline is not None and time.monotonic() >= deadline:
                return
            if not re.fullmatch(r"[1-9][0-9]{0,9}", name) or int(name) in busy:
                continue
            try:
                with _directory(marks, name) as journal:
                    if "result" in os.listdir(journal):
                        with _existing_lock(journal, "lock"):
                            _clean_tree(
                                pg,
                                plan,
                                int(name),
                                journal,
                                "result",
                                None,
                                preview,
                                cfg,
                                deadline=deadline,
                            )
            except BlockingIOError:
                continue
            except OSError, ValueError:
                print(f"retained protected work ordinal={name}", file=sys.stderr)


def _public_slot(worker):
    if not isinstance(worker, dict) or worker.keys() != {
        "slot",
        "windows",
        "idle_seconds",
        "waiting_for_publication",
    }:
        return False
    return (
        type(worker["slot"]) is int
        and 1 <= worker["slot"] <= 64
        and type(worker["windows"]) is int
        and 0 <= worker["windows"] < 2**53
        and type(worker["idle_seconds"]) in (int, float)
        and 0 <= worker["idle_seconds"] < 2**53
        and type(worker["waiting_for_publication"]) is bool
    )


def local_progress(cfg, plan):
    """Read only recent, public slot samples from this node's private spool."""
    result = {"state": "unavailable", "age_seconds": None, "workers": []}
    path = Path(cfg["spool"]) / plan / "status.json"
    try:
        snapshot = json.loads(path.read_bytes())
    except FileNotFoundError:
        return {**result, "state": "absent"}
    except OSError, ValueError:
        return result
    if not isinstance(snapshot, dict):
        return result
    stamp = snapshot.get("sampled_at")
    if type(stamp) not in (int, float) or not 0 < stamp < 2**53:
        return result
    age = time.time() - stamp
    if age < 0:
        return {**result, "state": "stale"}
    result["age_seconds"] = age
    # An old sample cannot establish current workers beyond a lease interval.
    if age >= cfg["lease_seconds"]:
        return {**result, "state": "stale"}
    workers = snapshot.get("workers")
    if isinstance(workers, list) and all(_public_slot(worker) for worker in workers):
        result.update(state="fresh", workers=workers)
    return result


def _finish_helper(pg, plan, cfg, lease, root):
    if root.name != f"{lease.ordinal}-{lease.attempt}-pass-{lease.part}-{lease.generation}":
        raise leases.PlanError("invalid helper directory")
    if root.parent != Path(cfg["spool"]) / plan:
        raise leases.PlanError("helper outside configured spool")
    with _spool_fd(root.parent) as base, _directory(base, root.name) as fd:
        names = os.listdir(fd)
        digest = None
        if "receipt.json" in names:
            try:
                if _helper_spec(fd, plan, cfg) != lease:
                    return
                digest = _json_file(fd, "receipt.json")["digest"]
                if not re.fullmatch(r"[0-9a-f]{64}", digest) or "pending.json" in names:
                    return
            except OSError, ValueError, KeyError, TypeError:
                return
        accepted = pass_queue.settle(pg, plan, cfg, lease, digest=digest)
        if (digest is not None and not accepted) or "pending.json" in names:
            # Keep both the lease and the digest for the bounded journal sweep.
            # A false result can also mean the original commit already won.
            return
        for name in ("input.jsonl", "clock", "receipt.json", "attempt.json"):
            with suppress(FileNotFoundError):
                os.unlink(name, dir_fd=fd)
        if os.listdir(fd):
            os.rename(root.name, root.name + ".interrupted", src_dir_fd=base, dst_dir_fd=base)
        else:
            os.rmdir(root.name, dir_fd=base)


def _prefetch(pg, cfg, plan, entries, active, mode, ahead):
    if mode != "resume":
        ahead.cancel()
        return
    now = time.monotonic()
    if not ahead.ready(now) or not any(
        child.tick and child.proc.poll() is None for child in active.values()
    ):
        return
    # Speculate only on ready work this node could run. Do not claim it or alter
    # admission, priorities or ownership if another worker gets there first.
    row = pg.execute(
        """SELECT ordinal FROM radio.harvest_job
        WHERE plan=%s AND state='ready' AND (only_node IS NULL OR only_node=%s)
        AND (resume_node IS NULL OR resume_node=%s) AND memory_mib<=%s AND threads<=%s
        ORDER BY resume_node IS NULL,only_node IS NULL,cost DESC,ordinal LIMIT 1""",
        (plan, cfg["node"], cfg["node"], cfg["budget_mib"], cfg["threads"]),
    ).fetchone()
    if row:
        (ordinal,) = row
        ahead.start(ordinal, entries[ordinal - 1]["metadata"], now)


def supervise(
    pg, cfg, plan, entries, spool, active, lock, restoring, takeover, readers=None, ahead=None
):
    """No database transaction spans decoding, transfer or waiting for a result."""
    node = cfg["node"]
    mode = leases.mode_of(pg, plan, node)
    parents = [lease for lease in active if not isinstance(lease, pass_queue.Helper)]
    renewed = leases.heartbeat(pg, plan, cfg, parents)
    # Settle sealed helper receipts before stopping their recording owner.
    for lease, child in sorted(
        active.items(), key=lambda pair: not isinstance(pair[0], pass_queue.Helper)
    ):
        root = child.root
        if isinstance(lease, pass_queue.Helper):
            if child.proc.poll() is None:
                freeze(child, mode == "pause")
                if (
                    mode != "stop"
                    and (child.paused or not child.stalled(cfg))
                    and pass_queue.settle(
                        pg,
                        plan,
                        cfg,
                        lease,
                        renew=True,
                        tick=child.tick if not child.paused else 0.0,
                    )
                ):
                    continue
                reap(child)
            _finish_helper(pg, plan, cfg, lease, root)
            del active[lease]
            continue
        if (lease.ordinal, lease.attempt) not in renewed:
            reap(child)
            if not reconcile(pg, plan, cfg, root, lease, readers):
                root.rename(root.with_suffix(".stale"))
            del active[lease]
            continue
        timeout = False
        stopping = mode == "stop"
        if child.proc.poll() is None:
            freeze(child, mode == "pause")
            if cfg.get("_passes") and not stopping:
                sample = None if child.paused else pass_queue.coordinate(pg, plan, cfg, lease, root)
                child.observe_helper(sample)
            timeout = not child.paused and child.stalled(cfg)
            if not stopping and not timeout:
                continue
            reap(child)
        if not reconcile(pg, plan, cfg, root, lease, readers):
            sealed = (root / "result/manifest.json").exists()
            error = None if timeout else progress.read(root / "error.json").get("error")
            if (
                not stopping
                and child.proc.returncode == -signal.SIGKILL
                and memory_kills() > child.oom
            ):
                error = "MemoryKill"
            crash = not stopping and not error
            if sealed and crash and leases.retry_publish(pg, plan, node, lease):
                active[lease] = start(root, child.slot, lock)
                continue
            leases.finish(
                pg,
                plan,
                node,
                lease.ordinal,
                lease.attempt,
                error=error,
                crash=crash,
                stopped=stopping,
            )
            root.rename(root.with_suffix(".interrupted"))
        del active[lease]
    if restoring and mode in ("resume", "drain"):
        restoring = not recovery(pg, plan, cfg, spool, lock, active, readers)
    stats = leases.counts(pg, plan)
    if cfg.get("_passes"):
        stats["open_passes"] = pass_queue.remaining(pg, plan)[1]
    closing = (
        not active and not stats.get("running") and not stats.get("ready") and not stats.get("kept")
    )
    while not restoring and mode == "resume" and len(active) + len(readers or ()) < cfg["workers"]:
        if shutil.disk_usage(spool).free <= cfg["floor_bytes"] + (1 + len(active)) * cfg.get(
            "reserve_bytes", 0
        ):
            break
        lease = pass_queue.claim(pg, plan, cfg, active, takeover) if cfg.get("_passes") else None
        if not lease:
            lease = leases.claim(
                pg, plan, cfg, active, takeover=takeover, discovery="discovery" in entries[0]
            )
        if not lease:
            break
        slots = {child.slot for child in active.values()}
        slot = next(n for n in range(1, cfg["workers"] + 1) if n not in slots)
        entry = discovery.work(pg, plan, lease.ordinal, entries[lease.ordinal - 1])
        root = setup(cfg, plan, entry, lease, slot, spool)
        active[lease] = start(root, slot, lock)
    sampled_at = time.time()
    now = time.monotonic()
    workers = [child.snapshot(now) for child in sorted(active.values(), key=lambda c: c.slot)]
    stats.update(mode=mode, local_open=len(active), sampled_at=sampled_at, workers=workers)
    progress.write(spool / "status.json", stats)
    telemetry.update(
        files_done=stats.get("done", 0),
        files_open=len(active),
        files_waiting=sum(stats.get(state, 0) for state in ("ready", "kept", "running", "error")),
        paused=int(mode == "pause"),
        worker_idle={worker["slot"]: worker["idle_seconds"] for worker in workers},
    )
    if mode != "stop" and readers is not None:
        readers.sweep(active)
    if ahead is not None:
        _prefetch(pg, cfg, plan, entries, active, mode, ahead)
    return restoring, mode == "stop" or (
        not active
        and not readers
        and not restoring
        and (mode == "drain" or (mode == "resume" and closing))
    )


def run(cfg, plan, entries):
    # A faulty keyring would fail every recording, so read it before claiming any.
    if path := {**os.environ, **cfg.get("env", {})}.get(dmr_keyring.VARIABLE):
        try:
            dmr_keyring.read(Path(path).expanduser())
        except dmr_keyring.KeyringError as error:
            raise leases.PlanError(str(error)) from None
    driver = importlib.import_module("psycopg")
    spool = Path(cfg["spool"]) / plan
    spool.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.environ["AIRSWEEPER_HARVEST_NODE"] = cfg["node"]
    telemetry.init("radio-harvest", source=__file__)
    active = {}
    pg = None
    restoring = True
    began = time.monotonic()
    initial = None
    if cfg.get("reference_plan") and progress.read(spool / "reference.json").get(
        "answer"
    ) != bundles.sha(Path(cfg["reference_results"]) / "answers.json"):
        raise leases.PlanError("run reference-check before joining")
    connected = last = time.monotonic()
    with (spool / "node.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        readers = Readbacks(cfg, plan, lock)
        ahead = (
            ReadAhead(cfg, lock)
            if cfg.get("stage_dir") and cfg.get("stage_read_ahead", True)
            else None
        )
        reporter = job_snapshots.Reporter(cfg["node"])
        next_sample = 0
        last_reading = None
        try:
            while True:
                readers.poll()
                try:
                    if pg is None:
                        pg = connect(cfg)
                        connected = last = time.monotonic()
                        pg.execute("SET statement_timeout='10s'")
                        from .changeover import work_entries

                        entries = work_entries(pg, plan, entries)
                        # Older queues lack a fenced progress channel. Leave
                        # their recording workers independent until a new seed.
                        cfg["_passes"] = reporting.supports_passes(pg)
                    pg.execute("SELECT 1")
                    now = time.monotonic()
                    if now - last >= cfg["lease_seconds"]:
                        connected = now
                    last = now
                    restoring, done = supervise(
                        pg,
                        cfg,
                        plan,
                        entries,
                        spool,
                        active,
                        lock,
                        restoring,
                        now - connected >= cfg["lease_seconds"],
                        readers,
                        ahead,
                    )
                    if reporter.enabled and (done or now >= next_sample):
                        next_sample = now + 15
                        try:
                            values, nodes = reporting.snapshot(
                                pg, plan, cfg["_passes"], supervising=True
                            )
                            reading = values | nodes.get(
                                cfg["node"], {"node.open": 0, "node.done": 0}
                            )
                            if not done or reading != last_reading:
                                reporter.snapshot(plan, reading)
                                last_reading = reading
                            if telemetry.enabled():
                                remaining = values["seconds.waiting"]
                                if initial is None:
                                    initial = remaining
                                telemetry.update(
                                    **leases.metrics(pg, plan, cfg["node"]),
                                    free_bytes=shutil.disk_usage(spool).free,
                                    seconds_waiting=remaining,
                                    speed=max(0, initial - remaining) / max(1, now - began),
                                    finish_time=values["finish"],
                                )
                        except driver.Error, OSError, ArithmeticError, ValueError, KeyError:
                            # Missing reporting privileges must not interrupt a lease.
                            pass
                    if done:
                        return
                except driver.OperationalError, driver.InterfaceError:
                    if pg is not None:
                        pg.close()
                    pg = None
                    print("Queue unavailable, retaining local results", file=sys.stderr, flush=True)
                time.sleep(min(0.5 if (active or readers) and pg else 3, cfg["lease_seconds"] / 4))
        finally:
            for child in active.values():
                child.signal(signal.SIGKILL)
            try:
                if ahead is not None:
                    ahead.close()
                reporter.close()
                readers.close()
            finally:
                if pg is not None:
                    pg.close()
                for child in active.values():
                    child.proc.wait(timeout=10)


def audit(cfg, plan, entries, ordinal, pg, legacy=None):
    entry = discovery.work(pg, plan, ordinal, entries[ordinal - 1])
    owner = None
    if legacy:
        source = Path(entry["metadata"])
        with bundles.immutable(legacy) as db:
            meta = recording.store.read_meta(source, sequential=True)
            [(rid,)] = db.execute(
                "SELECT recording FROM recording_identity WHERE location=?",
                (str(source.parent / meta.file),),
            )
        expected = bundles.audit_hash(legacy.parent, snapshot=legacy, recording=rid, source=source)
    else:
        found = pg.execute(
            """SELECT node,artifact,digest FROM radio.harvest_job
            WHERE plan=%s AND ordinal=%s AND state='done'""",
            (plan, ordinal),
        ).fetchone()
        if not found or not found[1] or found[0] == cfg["node"]:
            raise leases.PlanError("need a completed recording from another node")
        owner = leases.node_name(found[0])
        target = Path(cfg["results"]) / plan / str(ordinal) / str(found[1])
        bundles.verify(target, found[2])
        expected = bundles.audit_hash(target)
    if not leases.capacity(entry, {cfg["node"]: cfg}):
        raise leases.PlanError("incompatible recording")
    spool = Path(cfg["spool"]) / plan
    spool.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (spool / "node.lock").open("a") as lock, tempfile.TemporaryDirectory(dir=spool) as tmp:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if shutil.disk_usage(spool).free <= cfg["floor_bytes"] + cfg.get("reserve_bytes", 0):
            raise leases.PlanError("audit disk floor")
        folder = Path(tmp) / "result"
        progress.write(folder.parent / "input.jsonl", entry)
        with recording.prepare(cfg, entry, folder) as local:
            recording.record(cfg, entry, folder, folder, staged=local)
        if bundles.audit_hash(folder) != expected:
            if owner:
                with pg.transaction():
                    leases.control(pg, plan, owner, "drain")
                    leases.hold(pg, plan, owner, True)
                raise leases.PlanError(
                    f"recording audit mismatch: drained and held node {owner}; after investigation, "
                    f"use resume --node {owner} and allow-load --node {owner}"
                )
            raise leases.PlanError("recording audit mismatch")
        print("audit matched")


def node_argument(value):
    try:
        return leases.node_name(value)
    except leases.PlanError as error:
        raise argparse.ArgumentTypeError(str(error)) from None


def command(argv=None, *, prog=None):
    actions = {
        "reference-build": "Publish reference answers from an idle node.",
        "reference-check": "Check reference answers and record the receipt needed to join.",
        "seed": "Validate node capacity and install a new plan paused.",
        "adopt": "Adopt completed work from a closed store and release kept rows.",
        "import-acceptance": "Restore selected accepted results offline into a paused plan.",
        "status": "Print JSON totals, controls, errors and node counts.",
        "report": "Send one read-only snapshot of every plan and node to OTLP.",
        "run": "Recover and supervise work until stopped, drained or complete.",
        "clean-preview": "List retained attempts and sizes on an idle node without deleting anything.",
        "clean-attempt": "Check and remove one selected local attempt on an idle node.",
        "pause": "Freeze children while renewing leases.",
        "resume": "Clear the control at the selected scope.",
        "drain": "Finish open jobs without claiming more, then exit.",
        "stop": "End children and reserve their unfinished jobs for the node.",
        "release": "Fence attempts and free stopped work from a dead node.",
        "retry": "Queue a failed recording again.",
        "reject": "Keep completed non-legacy results and queue replacements.",
        "hold-load": "Withhold future loads from a producer.",
        "allow-load": "Remove the load hold from a producer.",
        "audit": "Replay another node's result or compare a closed store offline.",
        "verify": "Check the digests of accepted results.",
        "load": "Load eligible results, then top up earlier loads, or import a closed clip store.",
        "conversations": "Rebuild call groups on the partial replica.",
        "indexes": "Build missing search indexes without blocking loads.",
        "finalise": "Check loaded totals, build hourly counts and regroup calls.",
    }
    parser = argparse.ArgumentParser(
        prog=prog,
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="actions:\n" + "\n".join(f"  {name:<16} {help}" for name, help in actions.items()),
    )
    parser.add_argument("settings", type=Path, help="Path to the node settings JSON file.")
    parser.add_argument("action", choices=actions, metavar="ACTION", help="Action listed below.")
    parser.add_argument("--kept", type=Path, help="Plan and ordinals to reserve when seeding.")
    parser.add_argument("--acceptance", type=Path, help="Selected acceptance export in JSON lines.")
    parser.add_argument("--expected", type=int, help="Independent count of accepted recordings.")
    parser.add_argument("--all", action="store_true", help="Apply a control to the whole plan.")
    parser.add_argument("--legacy", type=Path, help="Path to a frozen legacy harvest database.")
    parser.add_argument("--ordinal", type=int, help="Select a recording by its one-based ordinal.")
    parser.add_argument("--node", type=node_argument, help="Select a node by its operator label.")
    parser.add_argument("--attempt", help="Exact attempt name from clean-preview.")
    parser.add_argument("--memory-mib", type=int, help="Set a new memory estimate for retry.")
    parser.add_argument("--clips", type=Path, help="Path to a closed single-machine clip store.")
    args = parser.parse_args(argv)
    if args.node and args.all:
        parser.error("--node conflicts with --all")
    if args.legacy and args.kept:
        parser.error("--legacy conflicts with --kept")
    if args.legacy and args.clips and args.action != "finalise":
        parser.error("--legacy conflicts with --clips")
    controls = ("pause", "resume", "drain", "stop")
    allowed = {
        "all": controls,
        "node": (*controls, "release", "retry", "reject", "hold-load", "allow-load"),
        "kept": ("seed",),
        "legacy": ("seed", "adopt", "import-acceptance", "audit", "verify", "load", "finalise"),
        "acceptance": ("import-acceptance",),
        "expected": ("import-acceptance",),
        "clips": ("load", "finalise"),
        "ordinal": ("load", "verify", "audit", "retry", "reject"),
        "memory_mib": ("retry",),
        "attempt": ("clean-attempt",),
    }
    for name, actions in allowed.items():
        if (
            getattr(args, name) is not None
            and getattr(args, name) is not False
            and args.action not in actions
        ):
            parser.error(f"--{name.replace('_', '-')} is not supported for {args.action}")
    if args.action == "clean-attempt" and not _ATTEMPT.fullmatch(args.attempt or ""):
        parser.error("select one --attempt from clean-preview")
    if args.ordinal is not None:
        if args.ordinal < 1:
            parser.error("--ordinal must be at least 1")
        if args.clips and args.action == "load":
            parser.error("--ordinal conflicts with --clips")
    cfg = settings(args.settings, reference=args.action in ("reference-build", "reference-check"))
    if args.action == "report":
        if not job_snapshots.observing():
            raise leases.PlanError("enable an OTLP metrics endpoint for queue reporting")
        with connect(cfg) as pg:
            pg.execute("SET statement_timeout='10s'")
            reporting.observe(pg, cfg["node"])
        return
    if args.action == "import-acceptance" and (
        not args.acceptance or not args.expected or args.expected < 1
    ):
        parser.error("provide --acceptance and a positive --expected count")
    raw = Path(cfg["plan"]).read_bytes()
    plan, entries = leases.parse_plan(raw, cfg["release"], discovery=True)
    deferred = "discovery" in entries[0]
    if deferred and (args.kept or args.legacy or args.action in ("adopt", "import-acceptance")):
        parser.error("discovery plans cannot adopt earlier results")
    nodes = cfg.get("nodes", {cfg["node"]: cfg})
    if args.action in ("reference-build", "reference-check"):
        spool = Path(cfg["spool"]) / plan
        spool.mkdir(mode=0o700, parents=True, exist_ok=True)
        with (spool / "node.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if args.action == "reference-build":
                recording.references(cfg, build=True)
            else:
                (spool / "reference.json").unlink(missing_ok=True)
                digest = bundles.sha(Path(cfg["reference_results"]) / "answers.json")
                recording.references(cfg)
                progress.write(spool / "reference.json", {"answer": digest})
        print("reference success")
        return
    if args.action == "audit" and args.legacy:
        if not args.ordinal or not 1 <= args.ordinal <= len(entries):
            parser.error("provide --ordinal in the plan")
        audit(cfg, plan, entries, args.ordinal, None, args.legacy.absolute())
        return
    if args.action == "run":
        run(cfg, plan, entries)
        return
    with connect(cfg) as pg:
        from .changeover import guard

        guard(pg, plan, args.action)
        if args.action in ("clean-preview", "clean-attempt"):
            spool = Path(cfg["spool"]) / plan
            with _spool_fd(spool) as base, _existing_lock(base, "node.lock"):
                if args.action == "clean-preview":
                    for name in sorted(os.listdir(base)):
                        if _ATTEMPT.fullmatch(name):
                            _clean_attempt(pg, plan, cfg, base, name, preview=True)
                elif not _clean_attempt(pg, plan, cfg, base, args.attempt):
                    raise leases.PlanError("cannot safely remove this attempt")
            return
        if args.action in ("verify", "load", "finalise"):
            # These actions can commit work before the final status report.
            leases.mode_of(pg, plan, cfg["node"])
        if args.action == "seed":
            prior = bundles.carry_over(args.legacy.absolute(), entries) if args.legacy else {}
            kept = ()
            if args.kept:
                data = json.loads(args.kept.read_bytes())
                kept = data["ordinals"]
                if data["plan"] != plan or len(set(kept)) != len(kept):
                    raise leases.PlanError("wrong kept list")
            leases.seed(pg, plan, entries, prior, nodes=nodes, kept=kept)
        elif args.action == "import-acceptance":
            from . import acceptance

            historical = acceptance.restore(
                pg, cfg, plan, entries, raw, args.acceptance, args.expected, args.legacy
            )
        elif args.action == "adopt":
            if not args.legacy:
                parser.error("provide the closed snapshot with --legacy")
            leases.adopt(pg, plan, bundles.carry_over(args.legacy.absolute(), entries))
        elif args.action == "audit":
            if not args.ordinal or not 1 <= args.ordinal <= len(entries):
                parser.error("provide --ordinal in the plan")
            audit(cfg, plan, entries, args.ordinal, pg)
        elif args.action in ("load", "verify"):
            from . import replica

            if args.clips and args.action == "load":
                replica.clips(pg, plan, args.clips.absolute())
            else:
                replica.consume(pg, cfg, plan, args.legacy, args.action == "load", args.ordinal)
        elif args.action == "indexes":
            from . import evidence, replica

            replica.initialise(pg)
            evidence.indexes(pg)
        elif args.action in ("conversations", "finalise"):
            from . import replica

            if args.action == "finalise":
                legacy = args.legacy.absolute() if args.legacy else None
                replica.compare(pg, cfg, plan, legacy, args.clips)
            replica.refresh(
                pg,
                plan,
                final=args.action == "finalise",
                scan_count=len(entries) if deferred else None,
            )
        elif args.action == "release":
            if not args.node:
                parser.error("name the dead node with --node")
            print("released", leases.release(pg, plan, args.node))
        elif args.action == "reject":
            print("rejected", leases.reject(pg, plan, args.node, args.ordinal))
        elif args.action in ("hold-load", "allow-load"):
            leases.hold(pg, plan, args.node or cfg["node"], args.action == "hold-load")
        elif args.action == "retry":
            leases.retry(pg, plan, args.ordinal, nodes, node=args.node, memory=args.memory_mib)
        elif args.action != "status":
            leases.control(pg, plan, "" if args.all else args.node or cfg["node"], args.action)
        stats = leases.counts(pg, plan)
        stats.update(
            mode=leases.mode_of(pg, plan, cfg["node"]),
            plan=plan,
            total=sum(
                stats.get(state, 0) for state in ("ready", "kept", "running", "error", "done")
            ),
        )
        if args.action == "import-acceptance":
            stats["historical_calls"] = historical
        if args.action == "status":
            if pg.execute("SELECT to_regclass('radio.harvest_pass')").fetchone()[0]:
                stats["remaining_cost"], stats["open_passes"] = pass_queue.remaining(pg, plan)
            if deferred:
                stats["unscanned"] = discovery.pending(pg, plan)
            stats["plan_size"] = len(entries)
            stats["omitted"] = len(entries) - stats["total"]
            stats["errors"] = list(
                pg.execute(
                    "SELECT ordinal,error,load_error FROM radio.harvest_job WHERE plan=%s AND (error IS NOT NULL OR load_error IS NOT NULL)",
                    (plan,),
                )
            )
            stats["controls"] = list(
                pg.execute(
                    "SELECT node,mode,hold_load FROM radio.harvest_control WHERE plan=%s", (plan,)
                )
            )
            stats["failed_ordinals"] = [
                r[0]
                for r in pg.execute(
                    """SELECT ordinal FROM radio.harvest_job WHERE plan=%s
                    AND (state='error' OR load_error IS NOT NULL) ORDER BY ordinal""",
                    (plan,),
                )
            ]
            stats["by_node"] = list(
                pg.execute(
                    "SELECT node,state,count(*) FROM radio.harvest_job WHERE plan=%s GROUP BY node,state ORDER BY node,state",
                    (plan,),
                )
            )
            stats["local_progress"] = local_progress(cfg, plan)
        print(json.dumps(stats))


def main(argv=None, *, prog=None) -> int:
    """Use the same private file permissions and safe errors from either entry point."""
    previous = os.umask(0o077)
    try:
        command(argv, prog=prog)
        return 0
    except leases.PlanError as error:
        sys.exit(str(error))
    except Exception as error:  # noqa: BLE001 - database errors can include private rows
        sys.exit("Cluster command failed: " + type(error).__name__)
    finally:
        os.umask(previous)


if __name__ == "__main__":
    main()
