"""Independent connections to a disposable PostgreSQL server."""

import importlib

import numpy as np
import pytest

from airsweeper import cli
from airsweeper.harvest import discovery, leases
from airsweeper.synth.scene import mix, write_scene

pytest_plugins = ["tests.test_listen_search"]


def test_scan_queue_before_first_load(postgres):
    from airsweeper.viewer import migrate

    pg, _ = postgres
    leases.seed(pg, "ordinary", [{"memory_mib": 1}], {})
    pg.execute("CREATE TABLE IF NOT EXISTS radio.harvest_scan (ordinal int)")
    migrate._new_schema(pg, "radio")
    pg.execute("CREATE TABLE radio.unrecognised (ordinal int)")
    with pytest.raises(ValueError, match="unsupported radio schema without migration history"):
        migrate._new_schema(pg, "radio")


def test_remote_discovery_retry_and_band_estimates(postgres):
    pg, _ = postgres
    cfg = {
        "node": "remote",
        "workers": 2,
        "threads": 2,
        "budget_mib": 32,
        "lease_seconds": 10,
        "input": "mock:stage",
    }
    local = dict(cfg, node="local", input=None)
    nodes = {"remote": cfg, "local": local}
    base = {
        "discovery": {},
        "memory_mib": 1,
        "band": 5,
        "seconds": 10,
        "rate_hz": 1000000,
        "cost": 20,
        "fetch_bytes": 100,
    }
    rows = [
        base,
        dict(base, band=8, seconds=15, cost=30, fetch_bytes=150),
        dict(base, seconds=3, cost=6, fetch_bytes=5),
    ]
    leases.seed(pg, "p", rows, {}, nodes=nodes)
    leases.control(pg, "p", "", "resume")

    def claim(worker):
        return leases.claim(pg, "p", worker, [], discovery=True)

    # The smallest recording gives this destination the most work per byte.
    old = claim(cfg)
    assert old.ordinal == 3
    assert leases.finish(pg, "p", "remote", 3, old.attempt, error="ScanError")
    leases.retry(pg, "p", 3, nodes)
    scan = claim(cfg)
    assert scan.ordinal == 3
    assert not discovery.complete(pg, "p", cfg, old, {})
    selected = {"cost": 12, "seconds": 3, "memory_mib": 2, "channels": ["200000000:15000:observe"]}
    assert discovery.complete(pg, "p", cfg, scan, selected)
    # A large unscanned recording now outweighs the read, but only its band changed.
    assert [(s["ordinal"], s["cost"]) for s in discovery.pending(pg, "p")] == [(1, 50), (2, 30)]
    large = claim(local)
    assert large.ordinal == 1
    assert claim(cfg).ordinal == 2
    assert not claim(local)
    read = claim(cfg)
    assert read.ordinal == 3 and read.memory == 2
    # Another scan can extend the queue while this reader holds its lease.
    assert discovery.complete(pg, "p", local, large, dict(selected, seconds=10, cost=40))
    assert leases.heartbeat(pg, "p", cfg, [read]) == {(3, read.attempt)}
    second = claim(local)
    assert second.ordinal == 1 and second.attempt == 2
    assert discovery.work(pg, "p", 1, rows[0])["channels"] == selected["channels"]
    assert leases.finish(pg, "p", "remote", 3, read.attempt, error="ReadError")
    leases.retry(pg, "p", 3, nodes)
    assert not claim(local)
    assert claim(cfg).ordinal == 3
    assert discovery.work(pg, "p", 3, rows[2])["channels"] == selected["channels"]
    assert [s["ordinal"] for s in discovery.pending(pg, "p")] == [2]


def test_empty_scan_and_read_capacity(postgres):
    pg, _ = postgres
    cfg = {"node": "one", "workers": 1, "threads": 1, "budget_mib": 8, "lease_seconds": 10}
    row = {"discovery": {}, "memory_mib": 1, "band": 2, "rate_hz": 1000000, "fetch_bytes": 12}
    leases.seed(pg, "p", [row, row], {})
    leases.control(pg, "p", "", "resume")
    silent = leases.claim(pg, "p", cfg, [], discovery=True)
    assert discovery.complete(pg, "p", cfg, silent, {})
    assert leases.counts(pg, "p") == {"ready": 1, "loaded": 0}
    other = leases.claim(pg, "p", cfg, [], discovery=True)
    selected = {"cost": 10, "seconds": 1, "memory_mib": 16, "channels": ["200000000:15000:observe"]}
    assert discovery.complete(pg, "p", cfg, other, selected)
    assert pg.execute("SELECT ordinal,error FROM radio.harvest_job").fetchall() == [
        (2, "ReadCapacity")
    ]
    assert not discovery.pending(pg, "p")
    larger = dict(cfg, budget_mib=16)
    leases.retry(pg, "p", 2, {"one": larger})
    assert leases.claim(pg, "p", larger, [], discovery=True).memory == 16


def test_fencing_and_controls(postgres):
    a, dsn = postgres
    cfg = {
        "node": "first",
        "workers": 3,
        "budget_mib": 9,
        "threads": 3,
        "lease_seconds": 5,
    }
    other = dict(cfg, node="second")
    leases.seed(
        a,
        "p",
        [
            {"memory_mib": 6, "only_node": "first"},
            {"memory_mib": 4},
            {"memory_mib": 9, "sensor_workers": 2},
            {"memory_mib": 10},
        ],
        {},
    )
    assert leases.claim(a, "p", cfg, []) is None
    leases.control(a, "p", "", "resume")
    with importlib.import_module("psycopg").connect(dsn.read_text(), autocommit=True) as b:
        with a.transaction():
            one = leases.claim(a, "p", cfg, [])
            assert one and one.ordinal == 1
            two = leases.claim(b, "p", other, [])
            assert two and two.ordinal == 2
        assert leases.claim(a, "p", cfg, [one]) is None
        assert leases.heartbeat(a, "p", cfg, [one, two]) == {(1, 1)}
        a.execute("UPDATE radio.harvest_job SET expires=now() WHERE ordinal=2")
        newer = leases.claim(a, "p", cfg, [], takeover=True)
        assert newer and newer.attempt == 2 and newer.ordinal == 2
        assert not leases.recover(b, "p", "second", 2, 1, "old")
        assert leases.finish(a, "p", "first", 2, 2, digest="fresh")
        assert leases.finish(a, "p", "first", 2, 2, digest="fresh")
        leases.control(b, "p", "second", "drain")
        assert not leases.claim(b, "p", other, [])
        assert leases.finish(a, "p", "first", 1, 1)
        assert leases.claim(a, "p", cfg, []) == leases.Lease(1, 2, 6, 1)
        a.execute("UPDATE radio.harvest_job SET expires=now() WHERE ordinal=1")
        assert leases.heartbeat(a, "p", cfg, [leases.Lease(1, 2, 6, 1)]) == {(1, 2)}
        assert leases.recover(a, "p", "first", 1, 2, "late")
        assert leases.claim(a, "p", cfg, []) == leases.Lease(3, 1, 9, 2)
        assert not leases.claim(a, "p", cfg, [])
        assert leases.counts(b, "p") == {"done": 2, "running": 1, "ready": 1, "loaded": 0}
        assert a.execute("SELECT digest FROM radio.harvest_job WHERE ordinal=2").fetchone() == (
            "fresh",
        )
        with pytest.raises(importlib.import_module("psycopg").errors.UniqueViolation):
            leases.seed(a, "p", [], {})


def test_reservations_and_retry(postgres):
    pg, _ = postgres
    cfg = {"node": "a", "workers": 3, "threads": 4, "budget_mib": 8, "lease_seconds": 5}
    b = dict(cfg, node="b")
    nodes = {"a": cfg, "b": b}
    rows = [
        {"memory_mib": 1},
        {"memory_mib": 8, "sensor_workers": 4},
        {"memory_mib": 1, "only_node": "a"},
        {"memory_mib": 2},
    ]
    with pytest.raises(ValueError, match="eligible"):
        leases.seed(pg, "p", [*rows, {"memory_mib": 9}], {}, nodes=nodes)
    leases.seed(pg, "p", rows, {}, nodes=nodes, kept=[1])
    leases.control(pg, "p", "", "resume")
    own = leases.claim(pg, "p", cfg, [])
    assert own.ordinal == 3
    small = leases.claim(pg, "p", cfg, [own])
    assert small == leases.Lease(4, 1, 2, 1)
    assert leases.finish(pg, "p", "a", 4, 1)
    with pytest.raises(ValueError, match="unexpected"):
        leases.adopt(pg, "p", {2: ("legacy", 1)})
    assert leases.counts(pg, "p")["kept"] == 1
    leases.adopt(pg, "p", {1: ("legacy", 1)})
    assert leases.finish(pg, "p", "a", 3, 1, stopped=True)
    assert leases.claim(pg, "p", cfg, []).ordinal == 3
    assert leases.release(pg, "p", "a") == 1
    assert not leases.finish(pg, "p", "a", 3, 2, digest="old")
    for n in range(3):
        assert leases.claim(pg, "p", cfg, []).ordinal == 3
        assert leases.finish(pg, "p", "a", 3, n + 3, crash=True)
    assert pg.execute(
        "SELECT state,error,crashes FROM radio.harvest_job WHERE ordinal=3"
    ).fetchone() == ("error", "WorkerExit", 3)
    leases.retry(pg, "p", 3, nodes)
    assert leases.claim(pg, "p", cfg, []).ordinal == 3
    assert leases.finish(pg, "p", "a", 3, 6, error="MemoryKill")
    with pytest.raises(ValueError, match="raise"):
        leases.retry(pg, "p", 3, nodes)
    leases.retry(pg, "p", 3, nodes, memory=4)
    assert leases.claim(pg, "p", cfg, []).memory == 4
    two = leases.claim(pg, "p", b, [])
    assert two.ordinal == 2
    pg.execute("UPDATE radio.harvest_job SET expires=now() WHERE ordinal=2")
    four = leases.claim(pg, "p", cfg, [])
    assert four.ordinal == 4
    assert leases.heartbeat(pg, "p", b, [two]) == {(2, 1)}
    assert leases.finish(pg, "p", "a", 4, 2, stopped=True)
    assert not leases.claim(pg, "p", b, [])
    assert leases.release(pg, "p", "a") == 2
    assert leases.claim(pg, "p", b, []).ordinal == 4
    assert leases.metrics(pg, "p", "a")["seconds_total"] == 0
    with pytest.raises(ValueError, match="choose"):
        leases.reject(pg, "p", None, None)


def test_remaining_capacity_and_reset(postgres):
    pg, _ = postgres
    cfg = {"node": "a", "workers": 3, "threads": 3, "budget_mib": 6, "lease_seconds": 5}
    entries = [
        {"memory_mib": 3},
        {"memory_mib": 5},
        {"memory_mib": 1, "sensor_workers": 3},
        {"memory_mib": 2},
    ]
    leases.seed(pg, "p", entries, {})
    leases.control(pg, "p", "", "resume")
    first = leases.claim(pg, "p", cfg, [])
    assert leases.claim(pg, "p", cfg, [first]) == leases.Lease(4, 1, 2, 1)
    assert leases.finish(pg, "p", "a", 4, 1, digest="accepted", fetched=50, published=12)
    assert leases.reject(pg, "p", None, 4) == 1
    assert leases.release(pg, "p", "a") == 1
    assert (
        pg.execute("""SELECT plan,ordinal,state,attempt,node,heartbeat,accepted,fetched,published
        FROM radio.harvest_job JOIN radio.harvest_plan USING(plan) WHERE ordinal IN (1,4) ORDER BY ordinal""").fetchall()
        == [("p", n, "ready", 1, None, None, None, 0, 0) for n in (1, 4)]
    )


def test_cost_order_from_planner_with_concurrent_claims(postgres, tmp_path):
    pg, dsn = postgres
    rng = np.random.default_rng(11)
    for name, seconds in [("a", 1), ("b", 4), ("c", 4), ("d", 2)]:
        iq = mix([], 200000000, 192000, seconds, rng)
        write_scene(tmp_path, name, iq, 200000000, 192000)
    path = tmp_path / "plan.jsonl"
    args = [
        "cluster-plan",
        str(tmp_path),
        "--reader",
        "observe",
        "--channel",
        "200010000:10000:observe",
    ]
    assert cli.main([*args, "--output", str(path)]) == 0
    plan, entries = leases.read_plan(path, "synthetic")
    assert [row["cost"] for row in entries] == [1, 4, 4, 2]
    cfg = {"node": "a", "workers": 2, "threads": 2, "budget_mib": 4096, "lease_seconds": 60}
    other = dict(cfg, node="b")
    leases.seed(pg, plan, entries, {}, nodes={"a": cfg, "b": other})
    leases.control(pg, plan, "", "resume")
    with importlib.import_module("psycopg").connect(dsn.read_text(), autocommit=True) as second:
        with pg.transaction():
            first = leases.claim(pg, plan, cfg, [])
            assert first.ordinal == 2
            # The other supervisor must not wait for the highest-ranked row to unlock.
            second.execute("SET lock_timeout = '2s'")
            parallel = leases.claim(second, plan, other, [])
            assert parallel.ordinal == 3
        assert leases.claim(pg, plan, cfg, [first]).ordinal == 4
        assert leases.claim(second, plan, other, [parallel]).ordinal == 1
    assert leases.counts(pg, plan) == {"running": 4, "loaded": 0}


def test_cost_order_after_resume_pin_and_free_capacity(postgres):
    pg, _ = postgres
    cfg = {"node": "a", "workers": 3, "threads": 4, "budget_mib": 4096, "lease_seconds": 60}
    entries = [
        {"memory_mib": 1024, "cost": 30},
        {"memory_mib": 4096, "cost": 900},
        {"memory_mib": 2048, "sensor_workers": 4, "cost": 800},
        {"memory_mib": 3072, "sensor_workers": 3, "cost": 600},
        {"memory_mib": 1024, "only_node": "a", "cost": 20},
        {"memory_mib": 512, "cost": 10},
    ]
    leases.seed(pg, "p", entries, {}, nodes={"a": cfg})
    leases.control(pg, "p", "", "resume")
    # Restart with a larger budget after stopping a cheap recording.
    assert leases.claim(pg, "p", dict(cfg, budget_mib=512), []).ordinal == 6
    assert leases.finish(pg, "p", "a", 6, 1, stopped=True)
    resumed = leases.claim(pg, "p", cfg, [])
    assert resumed == leases.Lease(6, 2, 512, 1)
    pinned = leases.claim(pg, "p", cfg, [resumed])
    assert pinned.ordinal == 5
    assert leases.finish(pg, "p", "a", 6, 2, digest="sealed")
    assert leases.claim(pg, "p", cfg, [pinned]) == leases.Lease(4, 1, 3072, 3)


def test_cost_order_impossible_job_reports_requirements(postgres):
    pg, _ = postgres
    nodes = {"a": {"budget_mib": 4096, "threads": 2}, "b": {"budget_mib": 2048, "threads": 4}}
    entries = [{"memory_mib": 512}, {"memory_mib": 3072, "sensor_workers": 3, "cost": 600}]
    with pytest.raises(leases.PlanError, match=r"ordinal 2.*3072 MiB.*3 threads"):
        leases.seed(pg, "p", entries, {}, nodes=nodes)
    # A corrected plan can be seeded with the same key: no partial queue survived.
    nodes["a"]["threads"] = 4
    leases.seed(pg, "p", entries, {}, nodes=nodes)
    leases.control(pg, "p", "", "resume")
    cfg = dict(nodes["a"], node="a", workers=1, lease_seconds=60)
    assert leases.claim(pg, "p", cfg, []).ordinal == 2
    assert leases.finish(pg, "p", "a", 2, 1, error="MemoryKill")
    with pytest.raises(leases.PlanError, match=r"ordinal 2.*5120 MiB.*3 threads"):
        leases.retry(pg, "p", 2, nodes, memory=5120)
    assert leases.counts(pg, "p") == {"ready": 1, "error": 1, "loaded": 0}


def test_cost_order_replay_keeps_selection_and_shortens_idle_tail(postgres):
    pg, _ = postgres
    # Two equal slots. The synthetic service times are fixed, not wall-clock measurements.
    seconds = [2, 99, 2, 2, 2, 18, 10, 80]
    cfg = {"workers": 1, "threads": 2, "budget_mib": 2048, "lease_seconds": 60}
    nodes = {name: dict(cfg, node=name) for name in ("a", "b")}

    def replay(plan, costs):
        rows = [{"memory_mib": 1245, "cost": cost} for cost in costs]
        # Omitted work must not enter admission or compete with the six selected jobs.
        rows[1]["memory_mib"] = 4096
        leases.seed(pg, plan, rows, {8: ("prior", 1)}, nodes=nodes, omit={2})
        leases.control(pg, plan, "", "resume")
        clocks = dict.fromkeys(nodes, 0)
        order = []
        for _ in range(6):
            node = min(nodes, key=clocks.__getitem__)
            job = leases.claim(pg, plan, nodes[node], [])
            order.append(job.ordinal)
            clocks[node] += seconds[job.ordinal - 1]
            assert leases.finish(pg, plan, node, job.ordinal, job.attempt, digest="sealed")
        assert leases.claim(pg, plan, nodes["a"], []) is None
        assert leases.counts(pg, plan) == {"done": 7, "loaded": 0}
        return order, sorted(clocks.values())

    # Equal estimates reproduce the former ordinal order with the same service times.
    assert replay("ordinal", [1] * len(seconds)) == ([1, 3, 4, 5, 6, 7], [14, 22])
    assert replay("estimated", seconds) == ([6, 7, 1, 3, 4, 5], [18, 18])


def test_memory_and_deadline(postgres, tmp_path, monkeypatch):
    import signal
    from unittest.mock import MagicMock

    from airsweeper.harvest import cluster

    pg, _ = postgres
    cfg = {"node": "a", "workers": 1, "threads": 1, "budget_mib": 1, "lease_seconds": 5}
    leases.seed(pg, "p", [{"memory_mib": 1}], {})
    for n in range(2):
        leases.control(pg, "p", "", "resume")
        lease = leases.claim(pg, "p", cfg, [])
        leases.control(pg, "p", "", "drain")
        root = tmp_path / f"1-{n + 1}"
        root.mkdir()
        proc = MagicMock(
            returncode=-signal.SIGKILL, poll=lambda n=n: None if n == 0 else -signal.SIGKILL
        )
        child = cluster.Child(root, proc, 1, last=0, began=-4000)
        active = {lease: child}
        killed = []
        monkeypatch.setattr(cluster, "memory_kills", lambda n=n: n)
        monkeypatch.setattr(cluster, "reap", killed.append)
        assert cluster.supervise(pg, cfg, "p", [{}], tmp_path, active, None, False, False) == (
            False,
            True,
        )
        assert not active
        assert killed == ([child] if n == 0 else [])
        assert pg.execute("SELECT state,error,crashes FROM radio.harvest_job").fetchone() == (
            ("ready", None, 1) if n == 0 else ("error", "MemoryKill", 1)
        )
