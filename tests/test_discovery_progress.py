"""Exercise the supervisor's idle deadline while a deferred scan reads invented IQ."""

import json
from types import SimpleNamespace
from unittest.mock import Mock

import numpy as np

from airsweeper import cli
from airsweeper.harvest import cluster, decode, leases, progress, recording
from airsweeper.sigmf import Reader
from airsweeper.synth.scene import mix, write_scene


def test_deferred_scan_progress_resets_idle_deadline(tmp_path, monkeypatch, capsys):
    centre, rate = 200_000_000, 192_000
    channel = f"{centre}:12000:observe"
    iq = mix([], centre, rate, 2, np.random.default_rng(1))
    write_scene(tmp_path, "noise", iq, centre, rate)
    args = ["cluster-plan", str(tmp_path), "--defer-scan", "--reader", "observe"]
    assert cli.main([*args, "--channel", channel]) == 0
    entry = json.loads(capsys.readouterr().out)
    cfg = {
        "node": "worker",
        "copy_slots": 1,
        "results": str(tmp_path / "results"),
        "idle_seconds": 10,
        "timeout_seconds": 60,
    }
    root = cluster.setup(cfg, "invented", entry, leases.Lease(1, 1, 1024, 1), 1, tmp_path)
    now = 1000.0
    clock = SimpleNamespace(monotonic=lambda: now)
    monkeypatch.setattr(cluster, "time", clock)
    monkeypatch.setattr(progress, "time", clock)
    monkeypatch.setattr(decode, "_clock", None)
    # The recording entry point normally changes the environment in a child process.
    monkeypatch.setattr(recording.os, "environ", dict(recording.os.environ))
    monkeypatch.delenv("AIRSWEEPER_RUN_CLOCK", raising=False)
    child = cluster.Child(root, Mock(), 1, began=now, last=now)

    read = Reader.read
    blocks = 0
    stalled = []

    def read_with_poll(reader, start, count):
        nonlocal blocks, now
        blocks += 1
        if blocks == 2:
            # Consume the first tick so it cannot mask a missing second tick.
            stalled.append(child.stalled(cfg))
        if blocks <= 2:
            # Each survey block takes less than the idle budget; together they exceed it.
            samples = read(reader, start, count)
            now += 6
            return samples
        if blocks == 3:
            stalled.append(child.stalled(cfg))
            # Poll during one blocked read, with no step completing between polls.
            now += 5
            stalled.append(child.stalled(cfg))
            now += 6
            stalled.append(child.stalled(cfg))
        return read(reader, start, count)

    monkeypatch.setattr(Reader, "read", read_with_poll)
    recording.execute(root)
    assert progress.read(root / "receipt.json")["scan"]["channels"] == [channel]
    first_poll, while_progressing, before_idle_deadline, after_idle_deadline = stalled
    assert after_idle_deadline, "blocked deferred scan did not stall"
    assert not (first_poll or while_progressing), "progressing deferred scan marked stalled"
    assert not before_idle_deadline, "blocked deferred scan stalled before the idle deadline"
