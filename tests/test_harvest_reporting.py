"""Shared queue snapshots from coordinators and a read-only observer."""

import json
import os

from airsweeper import cli, job_snapshots, telemetry
from airsweeper.harvest import cluster, leases, pass_queue, progress, reporting
from tests.test_harvest_pass_queue import node
from tests.test_job_snapshots import invented_machine
from tests.test_telemetry import receiving, signals

pytest_plugins = ["tests.test_listen_search"]


def readings(seen):
    rows = {}
    for metric in signals(seen)[2]:
        if not metric.name.startswith("radio.harvest."):
            continue
        for point in metric.gauge.data_points:
            attrs = {a.key: a.value.string_value for a in point.attributes}
            values = rows.setdefault((attrs["radio.node"], attrs.get("radio.plan")), {})
            key = metric.name.removeprefix("radio.harvest.")
            assert key not in values, "duplicate delivery"
            values[key] = getattr(point, point.WhichOneof("value"))
    return rows


def test_coordinators_publish_once(postgres, tmp_path, monkeypatch):
    pg, dsn = postgres
    invented_machine(monkeypatch)
    monkeypatch.delenv("AIRSWEEPER_HARVEST_METRICS_DIR", raising=False)
    monkeypatch.setenv("AIRSWEEPER_HARVEST_NODE", "")
    with receiving(monkeypatch) as seen:
        for count, alias in enumerate(("gold", "green"), 1):
            plan = "private-" + alias
            entries = [{"memory_mib": 1}] * count
            leases.seed(pg, plan, entries, {i: ("saved", i) for i in range(1, count + 1)})
            leases.control(pg, plan, "", "resume")
            cfg = node(tmp_path, alias) | {"dsn_file": str(dsn), "floor_bytes": 0}
            with monkeypatch.context() as env:
                if alias == "green":
                    env.delenv("OTEL_EXPORTER_OTLP_ENDPOINT")
                    env.setenv("AIRSWEEPER_HARVEST_METRICS_DIR", str(tmp_path))
                try:
                    cluster.run(cfg, plan, entries)
                finally:
                    telemetry.shutdown()
        files = list(tmp_path.glob("*.gauge"))
        assert len(files) == 1, "offline coordinator did not spool one snapshot"
        row = json.loads(files[0].read_text())
        for _ in range(2):
            assert job_snapshots.main([str(tmp_path), "--node", "green"]) == 0
    rows = readings(seen)
    assert rows.pop(("green", None))["processors"] == rows.pop(("gold", None))["processors"] == 4
    assert rows["green", row["plan"]]["files.done"] == 2
    assert {alias: values["files.done"] for (alias, _), values in rows.items()} == {
        "gold": 1,
        "green": 2,
    }
    assert len({plan for _, plan in rows}) == 2
    assert all(b"private-" not in body for _, body in seen)


def test_slowest_current_attempt_sets_finish(postgres, tmp_path):
    pg, _ = postgres
    cfg = node(tmp_path, "gold")
    leases.seed(pg, "p", [{"memory_mib": 1}] * 2, {})
    leases.control(pg, "p", "", "resume")
    for i in (1, 2):
        lease = leases.claim(pg, "p", cfg, [])
        root = tmp_path / str(i)
        root.mkdir()
        for part in (2, 3, 4):
            progress.write(
                root / "request.json",
                {"part": part, "total": 5, "settings": "s", "source": "x", "saved": [1]},
            )
            pass_queue.coordinate(pg, "p", cfg, lease, root)
            if part == 2:
                values, _ = reporting.snapshot(pg, "p", True)
                assert values["progress"] > 0 and not values["finish"]
    pg.execute(
        "UPDATE radio.harvest_pass SET advanced_at=to_timestamp(100 + ordinal*part) WHERE state='done'"
    )
    values, _ = reporting.snapshot(pg, "p", True)
    assert values["finish"] == 110 and values["passes.left"] == 4
    leases.control(pg, "p", "", "pause")
    assert not reporting.snapshot(pg, "p", True)[0]["finish"]
    leases.release(pg, "p", "gold")
    leases.control(pg, "p", "", "resume")
    assert leases.claim(pg, "p", cfg, [])
    values, _ = reporting.snapshot(pg, "p", True)
    assert not values["passes.done"] and not values["progress"] and not values["finish"]


def test_observe_pass_tail_without_workers(postgres, tmp_path, monkeypatch):
    pg, dsn = postgres
    cfg = node(tmp_path, "gold") | {
        "dsn_file": str(dsn),
        "plan": str(tmp_path / "absent"),
        "floor_bytes": 0,
    }
    settings = tmp_path / "settings"
    settings.write_text(json.dumps(cfg))
    plan = "private-plan"
    entry = {"memory_mib": 1, "cost": 999999}
    leases.seed(pg, plan, [entry], {})
    leases.seed(pg, "private-paused", [entry] * 3, {})
    leases.control(pg, plan, "", "resume")
    lease = leases.claim(pg, plan, cfg, [])
    root = tmp_path / "gold"
    for part in (2, 3, 4):
        progress.write(
            root / "request.json",
            {"part": part, "total": 6, "settings": "s", "source": "x", "saved": [1]},
        )
        pass_queue.coordinate(pg, plan, cfg, lease, root)
    helper = cfg | {"node": "green"}
    claim = pass_queue.claim(pg, plan, helper, [], False)
    assert pass_queue.settle(pg, plan, helper, claim, renew=True, tick=4)
    assert (
        pg.execute(
            "SELECT count(advanced_at) FROM radio.harvest_pass WHERE state='done'"
        ).fetchone()[0]
        == 2
    )
    pg.execute(
        "UPDATE radio.harvest_pass SET advanced_at=to_timestamp(1000 + 20*part) WHERE state='done'"
    )
    pg.execute("UPDATE radio.harvest_pass SET advanced_at=to_timestamp(1070) WHERE state='running'")
    for key in tuple(os.environ):
        if key.startswith(("OTEL_", "AIRSWEEPER_HARVEST_")):
            monkeypatch.delenv(key)
    with receiving(monkeypatch) as seen:
        assert cli.main(["cluster", str(settings), "report"]) == 0
    rows = readings(seen)
    assert len(rows) == 3 and all(label for _, label in rows)
    (paused,) = [r for r in rows.values() if r["paused"]]
    assert paused["files.waiting"] == 3
    active = {(alias, label): r for (alias, label), r in rows.items() if not r["paused"]}
    assert len({label for _, label in active}) == 1
    assert {alias: r["node.open"] for (alias, _), r in active.items()} == {"green": 1, "gold": 1}
    for values in active.values():
        assert [values["passes." + key] for key in ("done", "open", "left")] == [3, 2, 3]
        assert values["progress"] == 1070
        assert values["finish"] == 1130
    assert all(b"private-" not in body for _, body in seen)
