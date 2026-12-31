"""Private cross-node bank handoff on invented samples and a disposable queue."""

import json
import os
import resource
import time
from pathlib import Path

import numpy as np
import pytest

from airsweeper.harvest import (
    bundles,
    cluster,
    decode,
    leases,
    pass_queue,
    progress,
    recording,
    stream,
)
from tests.test_harvest_associations import HZ, _record

pytest_plugins = ["tests.test_listen_search"]


def node(tmp_path, name):
    (tmp_path / "results").mkdir(exist_ok=True)
    spool = tmp_path / name
    (spool / "p").mkdir(parents=True)
    return {
        "node": name,
        "threads": 2,
        "workers": 2,
        "budget_mib": 1024,
        "lease_seconds": 30,
        "spool": str(spool),
        "results": str(tmp_path / "results"),
        "result_floor_bytes": 0,
        "copy_slots": 1,
        "release": "test",
        "_passes": True,
    }


def test_pass_fences_priority_and_capacity(postgres, tmp_path):
    pg, _ = postgres
    a, b = node(tmp_path, "a"), node(tmp_path, "b")
    leases.seed(pg, "p", [{"memory_mib": 512, "cost": 12}] * 2, {})
    leases.control(pg, "p", "", "resume")
    first = leases.claim(pg, "p", a, [])
    second = leases.claim(pg, "p", a, [first])
    for lease, count in [(first, 3), (second, 5)]:
        root = cluster.setup(a, "p", {}, lease, 1, tmp_path / "a/p")
        progress.write(
            root / "request.json",
            {"part": 2, "total": count, "settings": "x", "source": "s", "saved": [1]},
        )
        pass_queue.coordinate(pg, "p", a, lease, root)
    assert pass_queue.remaining(pg, "p") == (19, 6)
    for bad in [
        {"budget_mib": 511},
        {"threads": 0},
        {"release": "other"},
        {"env": {"different": "yes"}},
    ]:
        assert pass_queue.claim(pg, "p", b | bad, [], False) is None
    leases.control(pg, "p", "b", "drain")
    assert not pass_queue.claim(pg, "p", b, [], False)
    leases.control(pg, "p", "b", "resume")
    remote = pass_queue.claim(pg, "p", b, [], False)
    assert (remote.ordinal, remote.part) == (2, 5)
    assert pass_queue.settle(pg, "p", b, remote, renew=True)
    pg.execute("UPDATE radio.harvest_pass SET expires=now() WHERE state='running'")
    newer = pass_queue.claim(pg, "p", a, [first], True)
    assert newer.part == 5 and newer.generation > remote.generation
    assert not pass_queue.settle(pg, "p", b, remote, digest="late")
    assert not pass_queue.claim(pg, "p", a, [first, newer], False)
    leases.release(pg, "p", "a")
    assert not pass_queue.settle(pg, "p", a, newer, digest="late")


def test_remote_dmr_join_after_stop(postgres, tmp_path, monkeypatch):
    pg, _ = postgres
    a, b = node(tmp_path, "a"), node(tmp_path, "b")
    _record(tmp_path, np.random.default_rng(1))
    entry = {
        "metadata": str(tmp_path / "slots.sigmf-meta"),
        "memory_mib": 512,
        "channels": [
            f"{HZ - 50000}:40000:observe",
            f"{HZ}:15000:packet-dmr",
            f"{HZ + 1000}:12500:observe",
        ],
    }
    monkeypatch.setattr(
        decode, "channel_passes", lambda requests, rate: [{r.tuning: 50000} for r in requests]
    )
    expected = tmp_path / "expected"
    recording.record(a, entry, expected, expected)
    leases.seed(pg, "p", [entry], {})
    leases.control(pg, "p", "", "resume")
    parent = leases.claim(pg, "p", a, [])
    root = cluster.setup(a, "p", entry, parent, 1, tmp_path / "a/p")
    original = progress.write
    reads = []
    blocks = stream.sequential_blocks

    def count(*args, **kwargs):
        reads.append(1)
        yield from blocks(*args, **kwargs)

    def supervisor(path, value):
        original(path, value)
        if path != root / "request.json":
            return
        pass_queue.coordinate(pg, "p", a, parent, root)
        if value["part"] == 2 and parent.attempt == 1:
            helper = pass_queue.claim(pg, "p", b, [], False)
            assert helper.part == 3
            other = cluster.setup(b, "p", entry, helper, 1, tmp_path / "b/p")
            recording.record(
                b,
                entry,
                other / "result",
                tmp_path / "unused",
                journal=other / "journal",
                exchange=other,
                helper=3,
            )
            receipt = progress.read(other / "receipt.json")
            assert pass_queue.settle(pg, "p", b, helper, digest=receipt["digest"])
        if value["part"] == 3 and parent.attempt == 1:
            raise InterruptedError("stop before import")

    monkeypatch.setattr(progress, "write", supervisor)
    monkeypatch.setattr(stream, "sequential_blocks", count)
    journal = tmp_path / "journal"
    with pytest.raises(InterruptedError, match="stop before import"):
        recording.record(
            a, entry, root / "result", tmp_path / "target", journal=journal, exchange=root
        )
    assert len(reads) == 3
    assert leases.finish(pg, "p", "a", 1, 1, stopped=True)
    parent = leases.claim(pg, "p", a, [])
    root = cluster.setup(a, "p", entry, parent, 1, tmp_path / "a/p")
    [archive] = Path(a["results"]).rglob("*.zip")
    original_archive = archive.read_bytes()
    archive.write_bytes(b"damaged")
    with pytest.raises(ValueError, match="pass digest mismatch"):
        recording.record(
            a, entry, root / "result", tmp_path / "target", journal=journal, exchange=root
        )
    assert not (root / "result/manifest.json").exists()
    assert leases.finish(pg, "p", "a", 1, 2, stopped=True)
    archive.write_bytes(original_archive)
    parent = leases.claim(pg, "p", a, [])
    root = cluster.setup(a, "p", entry, parent, 1, tmp_path / "a/p")
    recording.record(a, entry, root / "result", tmp_path / "target", journal=journal, exchange=root)
    assert len(reads) == 3
    assert bundles.audit_hash(root / "result") == bundles.audit_hash(expected)
    with bundles.immutable(root / "result/harvest.db") as db:
        links = [
            json.loads(value)["facts"]["association"]
            for (value,) in db.execute(
                "select fields from observations where json_extract(fields,'$.facts.association') is not null"
            )
        ]
        assert [link["frequency_hz"] for link in links] == [HZ]
    assert not list((root / "result").rglob("*.zip"))
    assert len(list(Path(a["results"]).rglob("*.zip"))) == 1


def measure_faults(cfg, entry, tmp_path, monkeypatch):
    # Keep interpreter startup and database setup out of the fault comparison.
    # Use the same recording for both arms and compare every stored row.
    audit = []
    scan = decode._scan
    for label in ("allocated", "reused"):
        faults = []

        def measure(*args, faults=faults, **kwargs):
            start = resource.getrusage(resource.RUSAGE_SELF).ru_minflt
            result = scan(*args, **kwargs)
            faults.append(resource.getrusage(resource.RUSAGE_SELF).ru_minflt - start)
            return result

        with monkeypatch.context() as patch:
            if label == "allocated":
                patch.setattr(stream.PowerBuffer, "measure", lambda self, iq: np.abs(iq) ** 2)
            patch.setattr(decode, "_scan", measure)
            folder = tmp_path / label
            recording.record(cfg, entry, folder, folder, journal=tmp_path / (label + "-journal"))
            audit.append(bundles.audit_hash(folder))
        print(f"{label}: minor faults by pass {faults}")
        assert len(faults) == 5
    assert audit[0] == audit[1]


def test_worker_scaling(postgres, tmp_path, monkeypatch):
    from airsweeper.synth.scene import mix, write_scene

    pg, _ = postgres
    monkeypatch.setenv("OTEL_SDK_DISABLED", "true")
    monkeypatch.setenv("OPENBLAS_NUM_THREADS", "1")
    centre = 200_000_000
    rate = 2_000_000
    duration = float(os.getenv("SYNTHETIC_PASS_SECONDS", "0.25"))
    iq = mix([], centre, rate, duration, np.random.default_rng(42))
    write_scene(tmp_path, "busy", iq, centre, rate)
    del iq
    entry = {
        "metadata": str(tmp_path / "busy.sigmf-meta"),
        "memory_mib": 1024,
        "channels": [f"{centre + i * 10000}:1010000:observe" for i in range(-16, 17)],
    }
    hashes = []
    for workers in (1, 3):
        plan = f"run{workers}"
        cfg = node(tmp_path, plan)
        cfg.update(workers=workers, threads=workers, budget_mib=workers * 1024, floor_bytes=0)
        spool = Path(cfg["spool"]) / plan
        spool.mkdir()
        leases.seed(pg, plan, [entry], {})
        leases.control(pg, plan, "", "resume")
        active = {}
        started = time.monotonic()
        faults = resource.getrusage(resource.RUSAGE_CHILDREN).ru_minflt
        peak = 0
        with (spool / "node.lock").open("a") as lock:
            try:
                while True:
                    _, done = cluster.supervise(
                        pg, cfg, plan, [entry], spool, active, lock, False, False
                    )
                    peak = max(peak, len(active))
                    if done:
                        break
                    assert time.monotonic() - started < 180
                    time.sleep(0.05)
            finally:
                for child in active.values():
                    cluster.reap(child)
        elapsed = time.monotonic() - started
        faults = resource.getrusage(resource.RUSAGE_CHILDREN).ru_minflt - faults
        print(
            f"{workers} workers: {elapsed:.2f}s, {faults / 5:.0f} minor faults per pass including startup"
        )
        assert peak == workers
        assert leases.counts(pg, plan) == {"done": 1, "loaded": 0}
        if workers > 1:
            assert (
                pg.execute(
                    "SELECT count(*) FROM radio.harvest_pass WHERE plan=%s AND digest IS NOT NULL",
                    (plan,),
                ).fetchone()[0]
                >= 2
            )
        result = Path(cfg["results"]) / plan / "1/1"
        hashes.append(bundles.audit_hash(result))
        with cluster._spool_fd(spool) as base:
            assert cluster._clean_attempt(pg, plan, cfg, base, "1-1.accepted")
        assert not list(result.parent.rglob("*.zip"))
    assert hashes[0] == hashes[1]
    if os.getenv("SYNTHETIC_PASS_SECONDS"):
        measure_faults(cfg, entry, tmp_path, monkeypatch)
