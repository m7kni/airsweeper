"""Exercise the harvest gauge boundary with invented nodes and an in-process receiver."""

import json
import os
import threading
from types import SimpleNamespace

import pytest
from opentelemetry.sdk.metrics.export import MetricExportResult

from airsweeper import job_snapshots
from tests.test_telemetry import receiving, signals

pytest_plugins = ("tests.test_telemetry",)


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    for key in tuple(os.environ):
        if key.startswith(("OTEL_", "AIRSWEEPER_HARVEST_")):
            monkeypatch.delenv(key)
    invented_machine(monkeypatch)


def invented_machine(monkeypatch):
    monkeypatch.setattr(os, "cpu_count", lambda: 4)
    monkeypatch.setattr(os, "getloadavg", lambda: (1.5, 2, 3))
    monkeypatch.setattr(os, "sysconf", lambda key: 4096 if key == "SC_PAGE_SIZE" else 1024)


def publish(node, plan):
    reporter = job_snapshots.Reporter(node)
    reporter.snapshot(
        plan,
        {"passes.done": 7, "passes.open": 2, "passes.left": 5, "progress": 1100, "paused": 0},
    )
    reporter.close()


def test_one_online_one_offline(receiver, monkeypatch, tmp_path):
    publish("gold", "private-first")
    with monkeypatch.context() as offline:
        offline.delenv("OTEL_EXPORTER_OTLP_ENDPOINT")
        offline.setenv("AIRSWEEPER_HARVEST_METRICS_DIR", str(tmp_path))
        publish("green", "private-second")
    (path,) = tmp_path.glob("*.gauge")
    row = json.loads(path.read_text())
    assert "private-second" not in path.read_text()
    for _ in range(2):
        assert job_snapshots.main([str(tmp_path), "--node", "green"]) == 0
    assert not path.exists()
    by_node = {}
    plans = set()
    for metric in signals(receiver)[2]:
        (point,) = metric.gauge.data_points
        attrs = {a.key: a.value.string_value for a in point.attributes}
        node = attrs["radio.node"]
        if node == "green":
            assert point.time_unix_nano == row["time_ns"]
        key = metric.name.removeprefix("radio.harvest.")
        if key not in {"processors", "load", "memory"}:
            plans.add(attrs["radio.plan"])
        else:
            assert "radio.plan" not in attrs
        readings = by_node.setdefault(node, {})
        assert key not in readings
        readings[key] = getattr(point, point.WhichOneof("value"))
    expected = {
        "passes.done": 7,
        "passes.open": 2,
        "passes.left": 5,
        "progress": 1100,
        "paused": 0,
        "processors": 4,
        "load": 1.5,
        "memory": 4194304,
    }
    assert by_node == {"gold": expected, "green": expected}
    assert len(plans) == 2 and row["plan"] in plans
    assert all(b"private-" not in body for _, body in receiver)


def test_only_valid_approved_rows_leave_the_relay(receiver, monkeypatch, tmp_path):
    monkeypatch.setenv("AIRSWEEPER_HARVEST_METRICS_DIR", str(tmp_path))
    publish("green", "private")
    (path,) = tmp_path.glob("*.gauge")
    row = json.loads(path.read_text())
    args = [str(tmp_path), "--node", "green"]
    assert job_snapshots.main([str(tmp_path), "--node", "gold"]) == 1
    for bad in (
        {**row, "plan": "private"},
        {**row, "values": {**row["values"], "memory": "private"}},
        {**row, "values": {**row["values"], "file": 20}},
        {**row, "values": {**row["values"], "load": float("nan")}},
        {**row, "time_ns": False},
    ):
        path.write_text(json.dumps(bad))
        assert job_snapshots.main(args) == 1
    path.unlink()
    target = tmp_path / "other"
    target.write_text(json.dumps(row))
    path.symlink_to(target)
    assert job_snapshots.main(args) == 1
    assert not receiver and path.is_symlink()


def test_retry_after_failure(receiver, tmp_path, monkeypatch):
    from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter

    monkeypatch.setenv("AIRSWEEPER_HARVEST_METRICS_DIR", str(tmp_path))
    publish("blue", "private")
    args = [str(tmp_path), "--node", "blue"]
    with monkeypatch.context() as patch:
        patch.setattr(OTLPMetricExporter, "export", lambda *_: MetricExportResult.FAILURE)
        assert job_snapshots.main(args) == 1
    assert job_snapshots.main(args) == 0
    assert any(metric.name == "radio.harvest.passes.left" for metric in signals(receiver)[2])


def test_relay_retries_snapshots_in_node_order(tmp_path, monkeypatch):
    monkeypatch.setenv("AIRSWEEPER_HARVEST_METRICS_DIR", str(tmp_path))
    samples = [
        ("green", "second", 400),
        ("green", "first", 100),
        ("green", "first", 300),
        ("gold", "first", 200),
    ]
    clock = iter(stamp for _, _, stamp in samples)
    monkeypatch.setattr(job_snapshots, "time", SimpleNamespace(time_ns=clock.__next__))
    for node, plan, _ in samples:
        publish(node, plan)

    accepted = []
    latest = {}
    reject_oldest = True

    def status_for(endpoint, body):
        # The processor gauge has a single series per node, shared across plans.
        (processors,) = (
            metric
            for metric in signals([(endpoint, body)])[2]
            if metric.name == "radio.harvest.processors"
        )
        (point,) = processors.gauge.data_points
        (node,) = (a.value.string_value for a in point.attributes if a.key == "radio.node")
        stamp = point.time_unix_nano
        # A non-retryable HTTP status leaves the retry to the next relay invocation.
        if (reject_oldest and (node, stamp) == ("green", 100)) or stamp <= latest.get(node, 0):
            return 400
        latest[node] = stamp
        accepted.append((node, stamp))
        return 200

    args = [str(tmp_path), "--node", "green", "--node", "gold"]
    with receiving(monkeypatch, status_for):
        assert job_snapshots.main(args) == 1
        first_accepted = accepted.copy()
        remaining = sorted(json.loads(path.read_text())["time_ns"] for path in tmp_path.iterdir())
        reject_oldest = False
        retry_exit = job_snapshots.main(args)

    assert accepted == [("gold", 200), ("green", 100), ("green", 300), ("green", 400)], (
        "relay retry did not deliver every snapshot in node order"
    )
    assert first_accepted == [("gold", 200)]
    assert remaining == [100, 300, 400]
    assert retry_exit == 0
    assert not list(tmp_path.iterdir())


def test_stalled_export_does_not_block_producer(receiver, monkeypatch):
    from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter

    entered = threading.Event()
    release = threading.Event()
    timed_out = threading.Event()

    def stall(*_):
        entered.set()
        if not release.wait(timeout=3):
            timed_out.set()
        return MetricExportResult.FAILURE

    monkeypatch.setattr(OTLPMetricExporter, "export", stall)
    reporter = job_snapshots.Reporter("green")
    try:
        for count in range(200):
            reporter.snapshot(
                "first",
                {
                    "passes.done": count,
                    "passes.open": 2,
                    "passes.left": 5,
                    "progress": 1100,
                    "paused": 0,
                },
            )
            assert entered.wait(timeout=2)
        assert not timed_out.is_set()
    finally:
        release.set()
        reporter.close()


def test_disabled_and_failed_storage(tmp_path, monkeypatch):
    monkeypatch.setenv("AIRSWEEPER_HARVEST_METRICS_DIR", str(tmp_path))
    monkeypatch.setenv("OTEL_SDK_DISABLED", "true")
    publish("gold", "private")
    monkeypatch.delenv("OTEL_SDK_DISABLED")
    publish("bad/node", "private")
    monkeypatch.setenv("AIRSWEEPER_HARVEST_METRICS_DIR", str(tmp_path / "missing"))
    publish("gold", "private")
    assert not list(tmp_path.iterdir())
