"""Prove staged input with synthetic SigMF and the real cluster reader."""

import json
import os
import select
import shutil
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock

import numpy as np
import pytest

from airsweeper.harvest import bundles, cluster, decode, leases, progress, recording, staging
from airsweeper.synth.scene import mix, write_scene


def source(root, name):
    noise = mix([], 0, 48000, 1, np.random.default_rng(7))
    write_scene(root, name, noise, 200000000, 48000)
    return root / f"{name}.sigmf-meta", root / f"{name}.sigmf-data"


def settings(tmp_path, **changes):
    cfg = {
        "node": "invented",
        "release": "synthetic",
        "spool": str(tmp_path / "spool"),
        "results": str(tmp_path / "results"),
        "plan": str(tmp_path / "plan.jsonl"),
        "dsn_file": str(tmp_path / "unused"),
        "stage_dir": str(tmp_path / "cache"),
        "workers": 1,
        "threads": 1,
        "copy_slots": 2,
        "budget_mib": 1024,
        "lease_seconds": 10,
        "floor_bytes": 0,
        "stage_floor_bytes": 80_000,
        "result_floor_bytes": 0,
    } | changes
    path = tmp_path / "node.json"
    path.write_text(json.dumps(cfg))
    return cluster.settings(path)


def payload(paths):
    return [(path.read_bytes(), path.stat().st_mtime_ns) for path in paths]


def verified(cfg):
    return sorted(Path(cfg["stage_dir"]).rglob(".verified"))


def test_worker_keeps_original_identity_and_source(tmp_path, monkeypatch):
    monkeypatch.setenv("OTEL_SDK_DISABLED", "true")
    monkeypatch.setenv("PYTHONPATH", str(tmp_path))
    (tmp_path / "worker_probe.py").write_text(
        """
import os, sys
from airsweeper.harvest.decode import scan

def local_only(work, token):
    remote = {os.fspath(work.path), os.fspath(work.path.parent / work.meta.file)}
    def deny(event, args):
        if event == 'open' and args[0] in remote:
            raise PermissionError('reader reopened the original recording')
    sys.addaudithook(deny)
    return scan(work, token)
"""
    )
    cfg = settings(tmp_path, stage_read_ahead=False, processor="worker_probe:local_only")
    paths = source(tmp_path, "scene")
    before = payload(paths)
    entry = {"metadata": str(paths[0]), "channels": ["200000000:10000:observe"]}
    spool = Path(cfg["spool"]) / "plan"
    spool.mkdir(parents=True)
    Path(cfg["results"]).mkdir()
    root = cluster.setup(cfg, "plan", entry, leases.Lease(1, 1, 512, 1), 1, spool)
    with (spool / "node.lock").open("a") as lock:
        child = cluster.start(root, 1, lock)
        try:
            assert child.proc.wait(timeout=15) == 0, (root / "error.json").read_text()
        finally:
            if child.proc.poll() is None:
                cluster.reap(child)
    target = Path(cfg["results"]) / "plan/1/1"
    receipt = json.loads((root / "receipt.json").read_bytes())
    bundles.verify(target, receipt["digest"])
    with bundles.immutable(target / "harvest.db") as db:
        assert db.execute("SELECT DISTINCT path FROM work").fetchall() == [(str(paths[0]),)]
        assert db.execute("SELECT location FROM recording_identity").fetchall() == [
            (str(paths[1]),)
        ]
    (ok,) = verified(cfg)
    assert payload([ok.parent / path.name for path in paths]) == before
    assert payload(paths) == before


@pytest.mark.parametrize("phase", ["copy", "readback", "reuse"])
def test_stage_progress_keeps_active_worker_alive(tmp_path, monkeypatch, phase):
    cfg = settings(tmp_path, idle_seconds=5, timeout_seconds=20)
    meta, samples = source(tmp_path, "scene")
    cached = None
    if phase == "reuse":
        with staging.acquire(cfg, meta) as local:
            cached = local.parent / samples.name
    entry = {"metadata": str(meta), "channels": ["200000000:10000:observe"]}
    root = cluster.setup(cfg, "invented", entry, leases.Lease(1, 1, 512, 1), 1, tmp_path)
    began = now = 1000.0
    clock = SimpleNamespace(monotonic=lambda: now)
    monkeypatch.setattr(cluster, "time", clock)
    monkeypatch.setattr(progress, "time", clock)
    monkeypatch.setattr(decode, "_clock", None)
    monkeypatch.setattr(recording.os, "environ", dict(recording.os.environ))
    monkeypatch.delenv("AIRSWEEPER_RUN_CLOCK", raising=False)
    child = cluster.Child(root, Mock(), 1, began=began, last=began)
    real_open = staging._open

    class ProbeComplete(Exception):
        """Stop before decoding once both deadlines have been exercised."""

    @contextmanager
    def slow_blocks(path, flags, mode):
        nonlocal now
        with real_open(path, flags, mode) as stream:
            blocks = 0
            previous_tick = 0.0

            def read(size):
                nonlocal blocks, now, previous_tick
                blocks += 1
                if blocks == 2:
                    # Consume the first tick; a one-off signal cannot protect the next block.
                    assert not child.stalled(cfg)
                    previous_tick = child.tick
                if blocks <= 2:
                    now += 3
                elif blocks == 3:
                    assert not child.stalled(cfg), "progressing staging worker marked stalled"
                    assert child.tick > previous_tick and child.windows == 0
                    previous_tick = child.tick
                    # No bytes complete during this blocked read.
                    now += 6
                    assert child.stalled(cfg), "blocked staging read did not stall"
                else:
                    now = began + cfg["timeout_seconds"] + 1
                    assert child.stalled(cfg), "staging escaped the overall deadline"
                    assert child.tick > previous_tick and child.last == now
                    raise ProbeComplete
                return stream.read(min(size, 16_384))

            def readinto(buffer):
                block = read(len(buffer))
                buffer[: len(block)] = block
                return len(block)

            yield SimpleNamespace(
                read=read, readinto=readinto, readable=stream.readable, fileno=stream.fileno
            )

    def staged_open(path, flags, mode):
        watched = {
            "copy": path == samples,
            "readback": path.parent.name == "partial" and path.name == samples.name,
            "reuse": path == cached,
        }[phase]
        return (
            slow_blocks(path, flags, mode)
            if watched and mode == "rb"
            else real_open(path, flags, mode)
        )

    monkeypatch.setattr(staging, "_open", staged_open)
    with pytest.raises(ProbeComplete):
        recording.execute(root)


@pytest.mark.parametrize(
    ("fault", "error"),
    [("short", "short recording copy"), ("changed", "recording changed during staging")],
)
def test_interrupted_stream_never_becomes_a_verified_pair(tmp_path, monkeypatch, fault, error):
    cfg = settings(tmp_path)
    meta, data = source(tmp_path, "scene")
    real_open = staging._open

    @contextmanager
    def changed_stream(flags, mode):
        with real_open(data, flags, mode) as stream:

            def read(size):
                if fault == "short":
                    return b""
                block = stream.read(size)
                mtime = data.stat().st_mtime_ns
                os.utime(data, ns=(mtime, mtime - 1_000_000))
                return block

            yield SimpleNamespace(read=read, fileno=stream.fileno)

    def changed_open(path, flags, mode):
        return changed_stream(flags, mode) if path == data else real_open(path, flags, mode)

    with monkeypatch.context() as patch:
        patch.setattr(staging, "_open", changed_open)
        with pytest.raises(staging.StageChanged, match=error), staging.acquire(cfg, meta):
            pytest.fail("an incomplete copy was exposed to the reader")
    assert not verified(cfg)
    assert not list(Path(cfg["stage_dir"]).rglob("*.sigmf-data"))
    with staging.acquire(cfg, meta) as local:
        assert local.read_bytes() == meta.read_bytes()
        assert (local.parent / data.name).read_bytes() == data.read_bytes()


def test_modified_cache_is_rebuilt_before_reuse(tmp_path):
    cfg = settings(tmp_path)
    meta, data = source(tmp_path, "scene")
    before = payload((meta, data))
    with staging.acquire(cfg, meta) as local:
        copy = local.parent / data.name
        corrupt = bytes([before[1][0][0] ^ 1]) + before[1][0][1:]
    copy.write_bytes(corrupt)
    os.utime(copy, ns=(before[1][1], before[1][1]))
    with staging.acquire(cfg, meta) as reopened:
        assert payload((reopened, reopened.parent / data.name)) == before
    assert payload((meta, data)) == before


def limit_disk(monkeypatch, cfg, capacity):
    cache = Path(cfg["stage_dir"])
    real_usage = shutil.disk_usage

    def usage(path):
        if Path(path).is_relative_to(cache):
            used = sum(p.stat().st_size for p in cache.rglob("*.sigmf-*"))
            return SimpleNamespace(free=capacity - used)
        return real_usage(path)

    monkeypatch.setattr(staging.shutil, "disk_usage", usage)


@pytest.mark.parametrize("slots", [1, 2])
def test_concurrent_jobs_share_a_pair_and_respect_slot_and_disk_limits(
    tmp_path, monkeypatch, slots
):
    cfg = settings(tmp_path, copy_slots=slots)
    first, samples = source(tmp_path, "first")
    second, _ = source(tmp_path, "second")
    limit_disk(monkeypatch, cfg, 370_000)  # Enough for one pair plus the floor, not two.
    copying, unblock = Event(), Event()
    real_open = staging._open
    opens = []

    def slow_open(path, flags, mode):
        if path == samples:
            opens.append(path)
            copying.set()
            assert unblock.wait(5), "copy barrier timed out"
        return real_open(path, flags, mode)

    def read():
        with staging.acquire(cfg, first) as local:
            return local, (local.parent / samples.name).read_bytes()

    monkeypatch.setattr(staging, "_open", slow_open)
    with ThreadPoolExecutor(max_workers=2) as pool:
        a = pool.submit(read)
        try:
            assert copying.wait(5)
            b = pool.submit(read)
            if slots == 1:
                # A prefetch must give way to the active demand copy.
                with staging.acquire(cfg, second, speculative=True) as local:
                    assert local is None
            else:
                with pytest.raises(staging.StageDiskFloor), staging.acquire(cfg, second):
                    pytest.fail("concurrent copies oversubscribed disk")
            assert not verified(cfg), "readers must not see an in-flight pair"
        finally:
            unblock.set()
        key, content = a.result(timeout=5)
        assert b.result(timeout=5) == (key, content)
    assert len(verified(cfg)) == len(opens) == 1
    assert content == samples.read_bytes()


def test_cancelled_reader_releases_pin_and_restart_reuses_verified_bytes(tmp_path, monkeypatch):
    cfg = settings(tmp_path)
    first, samples = source(tmp_path, "first")
    second, other = source(tmp_path, "second")
    before = payload((first, samples, second, other))
    command = """
import json, sys, time
from pathlib import Path
from airsweeper.harvest.staging import acquire
with acquire(json.loads(sys.argv[1]), Path(sys.argv[2])) as local:
    print(local, flush=True)
    time.sleep(30)
"""
    limit_disk(monkeypatch, cfg, 370_000)
    # The actual worker lock is owned by an independent process and dies with it.
    with subprocess.Popen(
        [sys.executable, "-c", command, json.dumps(cfg), str(first)],
        stdout=subprocess.PIPE,
        text=True,
    ) as job:
        try:
            assert job.stdout is not None and select.select([job.stdout], [], [], 10)[0]
            existing = Path(job.stdout.readline().strip())
            assert existing.is_file()
            with pytest.raises(staging.StageDiskFloor), staging.acquire(cfg, second):
                pytest.fail("an active recording was evicted")
            assert existing.is_file()
        finally:
            job.kill()
            job.wait(timeout=10)
    real_open = staging._open

    def remote_samples_are_slow(path, flags, mode):
        assert path != samples, "restart should not recopy verified samples"
        return real_open(path, flags, mode)

    with monkeypatch.context() as patch:
        patch.setattr(staging, "_open", remote_samples_are_slow)
        with staging.acquire(cfg, first) as local:
            assert local == existing
            assert (local.parent / samples.name).read_bytes() == before[1][0]
    with staging.acquire(cfg, second) as local:
        assert not existing.exists()
        assert (local.parent / other.name).read_bytes() == before[3][0]
    assert payload((first, samples, second, other)) == before


def test_read_ahead_moves_slow_storage_wait_out_of_next_reader(tmp_path, monkeypatch):
    first, _ = source(tmp_path, "first")
    second, slow = source(tmp_path, "slow")
    # Delay only the second dataset at the storage boundary, in both processes.
    extension = tmp_path / "sitecustomize.py"
    extension.write_text(
        """
import os, time
original = os.open
def slow_open(path, *args, **kwargs):
    if os.fspath(path) == os.environ['STAGE_TEST_SLOW']:
        time.sleep(0.25)
        with open(os.environ['STAGE_TEST_WAITS'], 'a') as output:
            print(os.getpid(), file=output)
    return original(path, *args, **kwargs)
os.open = slow_open
"""
    )
    waits = tmp_path / "waits"
    monkeypatch.setenv("STAGE_TEST_SLOW", str(slow))
    monkeypatch.setenv("STAGE_TEST_WAITS", str(waits))
    monkeypatch.setenv("PYTHONPATH", str(tmp_path))
    entries = [{"metadata": str(meta)} for meta in (first, second)]

    class Queue:
        def execute(self, _sql, _params):
            return SimpleNamespace(fetchone=lambda: (2,))

    for enabled in (False, True):
        waits.write_text("")
        cfg = settings(
            tmp_path, stage_dir=str(tmp_path / f"cache-{enabled}"), stage_read_ahead=enabled
        )
        folder = tmp_path / "result"
        with (tmp_path / "node.lock").open("a") as lock:
            ahead = staging.ReadAhead(cfg, lock)
            try:
                with recording.prepare(cfg, entries[0], folder) as current:
                    assert current.is_file()
                    if enabled:
                        reading = SimpleNamespace(
                            tick=time.monotonic(), proc=SimpleNamespace(poll=lambda: None)
                        )
                        cluster._prefetch(
                            Queue(), cfg, "plan", entries, {1: reading}, "resume", ahead
                        )
                        # A reader holding the preceding pair lets the slow fetch finish in parallel.
                        assert ahead.proc is not None and ahead.proc.wait(timeout=10) == 0
                # Start the next recording through the same prepare context used by the worker.
                command = """
import json, sys
from pathlib import Path
from airsweeper.harvest.recording import prepare
with prepare(json.loads(sys.argv[1]), json.loads(sys.argv[2]), Path(sys.argv[3])) as path:
    assert path.is_file()
"""
                with subprocess.Popen(
                    [
                        sys.executable,
                        "-c",
                        command,
                        json.dumps(cfg),
                        json.dumps(entries[1]),
                        str(folder),
                    ]
                ) as next_reader:
                    try:
                        assert next_reader.wait(timeout=10) == 0
                    finally:
                        if next_reader.poll() is None:
                            next_reader.kill()
                # The fake mount imposes exactly one 250 ms wait in each arm.
                # Compare which process paid it, not a wall-clock race on the test host.
                if enabled:
                    assert ahead.proc is not None and waits.read_text().split() == [
                        str(ahead.proc.pid)
                    ]
                else:
                    assert waits.read_text().split() == [str(next_reader.pid)]
            finally:
                ahead.close()
