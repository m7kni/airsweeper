"""Live HTTP receiver, generated workloads and parsed OTLP messages."""

import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from opentelemetry.proto.collector.logs.v1.logs_service_pb2 import ExportLogsServiceRequest
from opentelemetry.proto.collector.metrics.v1.metrics_service_pb2 import ExportMetricsServiceRequest
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest

from airsweeper import telemetry as ot


@pytest.fixture
def receiver(monkeypatch):
    with receiving(monkeypatch) as seen:
        yield seen


@contextmanager
def receiving(monkeypatch, status_for=None):
    seen = []
    for signal in ("TRACES", "METRICS", "LOGS"):
        monkeypatch.delenv(f"OTEL_EXPORTER_OTLP_{signal}_ENDPOINT", raising=False)

    class Sink(BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            seen.append((self.path, body))
            self.send_response(200 if status_for is None else status_for(self.path, body))
            self.send_header("Content-Type", "application/x-protobuf")
            self.end_headers()

        def log_message(self, format, *args):
            pass

    with ThreadingHTTPServer(("localhost", 0), Sink) as server:
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", f"http://localhost:{server.server_port}")
        monkeypatch.delenv("OTEL_SDK_DISABLED", raising=False)
        try:
            yield seen
        finally:
            ot.shutdown()
            server.shutdown()
            thread.join(timeout=2)


def signals(seen):
    logs, spans, metrics = [], [], []
    for endpoint, body in seen:
        if endpoint == "/v1/logs":
            for r in ExportLogsServiceRequest.FromString(body).resource_logs:
                for scope in r.scope_logs:
                    logs.extend(scope.log_records)
        if endpoint == "/v1/traces":
            for r in ExportTraceServiceRequest.FromString(body).resource_spans:
                for scope in r.scope_spans:
                    spans.extend(scope.spans)
        if endpoint == "/v1/metrics":
            for r in ExportMetricsServiceRequest.FromString(body).resource_metrics:
                for scope in r.scope_metrics:
                    metrics.extend(scope.metrics)
    return logs, spans, metrics


def resources(seen):
    signals = (
        ("/v1/traces", ExportTraceServiceRequest, "resource_spans"),
        ("/v1/metrics", ExportMetricsServiceRequest, "resource_metrics"),
        ("/v1/logs", ExportLogsServiceRequest, "resource_logs"),
    )
    return {
        path: [
            {a.key: a.value.string_value for a in group.resource.attributes}
            for endpoint, body in seen
            if endpoint == path
            for group in getattr(request.FromString(body), field)
        ]
        for path, request, field in signals
    }


@pytest.mark.parametrize("host", [None, "operator.example"])
def test_otlp_resource_attributes(receiver, monkeypatch, host):
    from importlib.metadata import entry_points, version

    from opentelemetry.sdk.resources import Resource

    # If enabled by mistake, host detection would see only invented values.
    (detector,) = entry_points(group="opentelemetry_resource_detector", name="host")
    monkeypatch.setattr(
        detector.load(), "detect", lambda self: Resource({"host.name": "detected.example"})
    )
    monkeypatch.setenv("OTEL_EXPERIMENTAL_RESOURCE_DETECTORS", "host")
    monkeypatch.setenv("OTEL_TRACES_SAMPLER", "always_on")
    monkeypatch.setenv("OTEL_SERVICE_NAME", "operator-service")
    monkeypatch.setenv(
        "OTEL_RESOURCE_ATTRIBUTES",
        "deployment.environment.name=synthetic%20test,service.name=other,"
        "service.namespace=other,service.version=other,radio.node=operator-node"
        + (f",host.name={host}" if host else ""),
    )
    ot.init("example")
    ot.start().finish()
    ot.shutdown()

    for path, groups in resources(receiver).items():
        assert groups, path
        for attrs in groups:
            assert attrs["service.version"] == version("airsweeper"), (
                "service.version must match the installed airsweeper version"
            )
            assert attrs["service.name"] == "example"
            assert attrs["service.namespace"] == "airsweeper"
            assert attrs["deployment.environment.name"] == "synthetic test"
            assert attrs["telemetry.sdk.language"] == "python"
            assert attrs["telemetry.sdk.name"] == "opentelemetry"
            assert attrs["telemetry.sdk.version"] == version("opentelemetry-sdk")
            assert attrs.get("host.name") == host
            assert attrs["radio.node"] == "operator-node"

    # An operator's resource attribute must not become an application metric label.
    _, _, metrics = signals(receiver)
    files_done = next(m for m in metrics if m.name == "radio.job.files.done")
    assert all(a.key != "radio.node" for p in files_done.gauge.data_points for a in p.attributes)


@pytest.mark.parametrize(
    ("alias", "role", "expected"),
    [
        ("pool", "main", "pool-main"),
        ("pool", "worker", "pool-worker"),
        ("invalid/alias", "main", None),
    ],
)
def test_otlp_resource_instance(receiver, monkeypatch, alias, role, expected):
    from uuid import UUID

    monkeypatch.setenv("OTEL_RESOURCE_ATTRIBUTES", f"service.instance.id={alias}")
    monkeypatch.setenv("OTEL_TRACES_SAMPLER", "always_on")
    ot.init("example", role)
    ot.start().finish()
    ot.shutdown()

    instances = set()
    for path, groups in resources(receiver).items():
        assert groups, path
        instances.update(attrs["service.instance.id"] for attrs in groups)
    (instance,) = instances
    if expected:
        assert instance == expected
    else:
        assert UUID(instance).version == 4


@pytest.mark.parametrize("sdk_diagnostics", ["false", "true"], ids=["job-metrics", "with-sdk"])
def test_dashboard_uses_exported_metrics(receiver, monkeypatch, sdk_diagnostics, tmp_path):
    import json
    import re
    import time
    from pathlib import Path

    from opentelemetry.sdk.metrics import Meter

    monkeypatch.setenv("OTEL_PYTHON_SDK_INTERNAL_METRICS_ENABLED", sdk_diagnostics)
    # Job instruments need a reference entry even before their first sample.
    # SDK diagnostics have a separate reference and can register hidden instruments.
    registered = set()

    def track(create):
        def tracked(*args, **kwargs):
            instrument = create(*args, **kwargs)
            if instrument.name.startswith("radio.job."):
                registered.add(instrument.name)
            return instrument

        return tracked

    for name in dir(Meter):
        if name.startswith("create_"):
            monkeypatch.setattr(Meter, name, track(getattr(Meter, name)))

    from airsweeper import job_snapshots
    from tests.test_job_snapshots import invented_machine, publish

    with monkeypatch.context() as patch:
        patch.delenv("AIRSWEEPER_HARVEST_METRICS_DIR", raising=False)
        invented_machine(patch)
        publish("gold", "first")
        # A standalone observer supplies the queue gauges as well as pass counts.
        assert job_snapshots.observe(
            "green",
            "second",
            {
                "passes.done": 2,
                "passes.open": 1,
                "passes.left": 3,
                "progress": 100,
                "paused": 0,
                "files.waiting": 1,
                "seconds.waiting": 30.0,
                "finish": 130.0,
            },
            time.time_ns(),
        )
    monkeypatch.setenv("AIRSWEEPER_RECORDER_NAME", "ochre")
    ot.init("example")
    recorder = ot.RecorderMetrics()
    recorder.state("recording", frequency=50000000, sample_rate=500000)
    recorder.saved(2, 8000000, 0)
    job = ot.start()
    job.phase("decode")
    job.stage("decode", 1, "dmr", passed=2, failed=1, results=2)
    job.rows(2)
    ot.update(
        files_waiting=1,
        files_open=1,
        seconds_waiting=3,
        finish_time=100,
        input_wait=2,
        memory=1000,
        paused=1,
        worker_idle={1: 2},
        crashes=1,
        expired=1,
        errors=1,
        free_bytes=1000,
        load_delay=4,
        calls_done=1,
        calls_waiting=1,
        calls_failed=1,
        gpu_memory=1024,
    )
    with job.reader("dmr"):
        deadline = time.monotonic() + 6
        while time.monotonic() < deadline:
            if any(b"radio.job.reader.elapsed" in body for _, body in receiver):
                break
            time.sleep(0.02)
        job.child("python", 0.1, 1, restarted=True)
    job.outcome("dmr", 1)
    job.finish(seconds=3)
    ot.start().finish(error="ExitCode")
    ot.shutdown()

    # The Viewer tab consumes the same receiver's HTTP and pool histograms.
    from psycopg_pool import AsyncConnectionPool, PoolTimeout
    from starlette.testclient import TestClient

    from airsweeper import diagnostics
    from airsweeper.viewer import create_app
    from tests.viewer.test_app import settings

    async def unavailable(*args, **kwargs):
        raise PoolTimeout

    monkeypatch.setattr(AsyncConnectionPool, "getconn", unavailable)
    with (
        diagnostics.command("viewer"),
        TestClient(create_app(settings(tmp_path)), "http://localhost") as client,
    ):
        assert client.get("/api/v1/health").json()["database"]["state"] == "unavailable"
    _, _, metrics = signals(receiver)
    root = Path(__file__).parents[1]
    reference = (root / "docs" / "telemetry.md").read_text()
    documented = set(re.findall(r"^\| `(radio\.job\.[\w.]+)`", reference, re.MULTILINE))
    assert registered, "No job metrics registered"
    assert not (missing := registered - documented), f"Undocumented job metrics: {sorted(missing)}"
    assert not (stale := documented - registered), f"Unregistered job metrics: {sorted(stale)}"

    if sdk_diagnostics == "false":
        # The delivery panel is opt-in. Keep the ordinary job proof independent
        # and supply only SDK measurements from a second, opted-in command.
        assert not any(m.name.startswith("otel.sdk.") for m in metrics)
        monkeypatch.setenv("OTEL_PYTHON_SDK_INTERNAL_METRICS_ENABLED", "true")
        ot.init("example")
        ot.start().finish()
        ot.shutdown()
        metrics.extend(m for m in signals(receiver)[2] if m.name.startswith("otel.sdk."))

    exported = set()
    for metric in metrics:
        name = metric.name.replace(".", "_")
        # Prometheus skips a unit already present as a token, such as seconds_done.
        unit = {"s": "seconds", "By": "bytes", "1": "ratio", "Hz": "hertz"}.get(metric.unit)
        if unit and unit not in name.split("_"):
            name += "_" + unit
        if metric.HasField("histogram"):
            exported.update(name + suffix for suffix in ("_bucket", "_count", "_sum"))
        elif metric.HasField("sum"):
            exported.add(name + "_total")
        else:
            exported.add(name)

    path = root / "deploy" / "airsweeper-jobs.json"
    spec = json.loads(path.read_text())["spec"]
    panels = spec["elements"]
    refs = re.findall(r'"kind": "ElementReference", "name": "([^"]+)"', json.dumps(spec["layout"]))
    assert sorted(refs) == sorted(panels)
    sources = {
        v["spec"]["pluginId"]: "${" + v["spec"]["name"] + "}"
        for v in spec["variables"]
        if v["kind"] == "DatasourceVariable"
    }
    for variable in spec["variables"]:
        if variable["kind"] == "DatasourceVariable":
            assert {"text", "value"} <= variable["spec"]["current"].keys()
    queries = [v["spec"]["query"] for v in spec["variables"] if v["kind"] == "QueryVariable"]
    for panel in panels.values():
        queries.extend(q["spec"]["query"] for q in panel["spec"]["data"]["spec"]["queries"])
    required = set()
    for q in queries:
        assert q["datasource"]["name"] == sources[q["group"]]
        if q["group"] == "prometheus":
            expr = q["spec"].get("expr") or q["spec"]["query"]
            names = re.findall(r"\b[a-zA-Z_:][\w:]*?(?=\{)|\bradio_job_\w+", expr)
            assert names, expr
            required.update(names)
    assert "radio_job_results_total" in required
    assert required <= exported, required - exported


def test_overlapping(receiver):
    ot.init("example")
    first = ot.start("first.iq")
    other = ot.start("second.iq")
    worker = ot.start("first.iq", parent=first.token, kind="worker")
    worker.phase("decode")
    worker.stage("decode", 1, "dmr", passed=2)
    worker.stage("decode", 3, "dmr", passed=3)
    other.finish(seconds=10)
    worker.finish(seconds=4)
    first.finish(seconds=4)
    ot.shutdown()
    logs, spans, metrics = signals(receiver)
    assert sorted(s.name for s in spans) == [
        "decode",
        "queue",
        "queue",
        "queue",
        "recording",
        "recording",
        "worker",
    ]
    child = next(s for s in spans if s.name == "worker")
    assert child.trace_id.hex() == first.token["traceId"] != other.token["traceId"]
    assert child.parent_span_id.hex() == first.token["spanId"] == child.links[0].span_id.hex()
    assert {s.trace_id for s in spans} == {r.trace_id for r in logs}
    assert {r.body.string_value for r in logs} >= {"start", "phase", "file_done", "finish"}
    checks = next(m for m in metrics if m.name == "radio.job.checks")
    assert sum(p.as_int for p in checks.sum.data_points) == 5
    assert all("first.iq" not in str(m) for m in metrics)


def test_exception_reported_once(receiver):
    import socket

    ot.init("example")
    parent = ot.start()
    child = ot.start(parent=parent.token, kind="worker")
    child.phase("write")
    child.child("python", 0.02, 1, b"never-export-this")
    child.child("zstd", 0.03, 1, b"Broken pipe\n")
    try:
        raise ValueError("never-export-this")
    except ValueError as exc:
        child.finish(error=exc)
    parent.finish(error="ValueError", reported=True)
    ot.shutdown()
    logs, spans, _ = signals(receiver)
    assert sorted(s.name for s in spans) == ["queue", "queue", "recording", "worker", "write"]
    worker = next(s for s in spans if s.name == "worker")
    for span in spans:
        left_queue = span.name == "queue" and span.parent_span_id == worker.span_id
        assert span.status.code == (0 if left_queue else 2)
    assert sum(len(s.events) for s in spans) == 1
    (error,) = [r for r in logs if r.body.string_value == "failure"]
    attrs = {a.key: a.value.string_value for a in error.attributes}
    assert attrs["exception.type"] == "ValueError" and attrs["radio.phase"] == "write"
    assert "test_exception_reported_once" in attrs["exception.stacktrace"]
    assert error.trace_id.hex() == parent.token["traceId"]
    raw = b"".join(body for _, body in receiver)
    assert b"Broken pipe" in raw and b"never-export-this" not in raw
    assert socket.gethostname().encode() not in raw


def test_unsampled_and_disabled(receiver, monkeypatch):
    ot.init("example")
    incoming = {"traceId": "a" * 32, "spanId": "b" * 16, "traceFlags": 0}
    ot.start(parent=incoming, kind="worker").finish()
    ot.shutdown()
    logs, spans, _ = signals(receiver)
    assert not spans and logs and all(r.trace_id.hex() == incoming["traceId"] for r in logs)
    receiver.clear()
    monkeypatch.setenv("OTEL_SDK_DISABLED", "true")
    ot.init("example")
    job = ot.start()
    assert job.token is None
    job.phase("load")
    job.finish()
    ot.shutdown()
    assert not receiver


def test_sigterm(receiver):
    import signal
    import subprocess
    import sys

    # Short sleeps, because a signal just before signal.pause() is only handled after it.
    code = """from airsweeper import telemetry as t
import time
t.init('example')
job=t.start()
print(job.token['traceId'],flush=True)
while True: time.sleep(0.05)
"""
    with subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True) as proc:
        assert proc.stdout is not None
        trace = proc.stdout.readline().strip()
        proc.terminate()
        assert proc.wait(timeout=4) == -signal.SIGTERM
    logs, spans, _ = signals(receiver)
    assert sorted(s.name for s in spans) == ["queue", "recording"]
    assert all(s.trace_id.hex() == trace and s.status.code == 2 for s in spans)
    assert [r.body.string_value for r in logs].count("failure") == 1


def test_command_exit_code(receiver):
    import subprocess
    import sys

    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "airsweeper.telemetry",
            "--",
            sys.executable,
            "-c",
            "import sys; print('private-argument',file=sys.stderr); sys.exit(7)",
        ],
        capture_output=True,
        check=False,
        timeout=6,
    )
    assert result.returncode == 7
    assert b"private-argument" in result.stderr
    logs, spans, _ = signals(receiver)
    (child,) = [r for r in logs if r.body.string_value == "child"]
    assert {a.key: a.value.int_value for a in child.attributes}["radio.exit_code"] == 7
    assert b"private-argument" not in b"".join(body for _, body in receiver)
    assert any(s.name == "command" and s.status.code == 2 for s in spans)


def test_disconnected_receiver_and_saturation(monkeypatch):
    import socket
    import time

    with socket.socket() as closed:
        closed.bind(("localhost", 0))
        monkeypatch.setenv(
            "OTEL_EXPORTER_OTLP_ENDPOINT", f"http://localhost:{closed.getsockname()[1]}"
        )
        monkeypatch.delenv("OTEL_SDK_DISABLED", raising=False)
        started = time.monotonic()
        ot.init("example")
        work = ot.start()
        for _ in range(4000):
            work.stage("decode", 0.1, decoder="unknown")
        work.finish()
        ot.shutdown()
        assert time.monotonic() - started < 4


def test_skipped_recording(receiver):
    ot.init("example")
    job = ot.start()
    job.phase("stage")
    job.log("skip", reason="Cancelled")
    job.finish()
    ot.shutdown()
    logs, spans, metrics = signals(receiver)
    assert "skip" in [r.body.string_value for r in logs]
    assert "file_done" not in [r.body.string_value for r in logs]
    assert all(s.status.code == 0 for s in spans)
    assert any(s.name == "stage" and s.end_time_unix_nano >= s.start_time_unix_nano for s in spans)
    total = next(m for m in metrics if m.name == "radio.job.files.done")
    assert total.gauge.data_points[0].as_int == 0


@pytest.mark.parametrize("explicit", [False, True])
@pytest.mark.parametrize("outcome", ["load", "finish", "failure"])
def test_queue_starts_at_recording_start(receiver, monkeypatch, explicit, outcome):
    import time
    from types import SimpleNamespace

    now = time.time_ns()
    clock = SimpleNamespace(time_ns=lambda: now, monotonic=time.monotonic)
    monkeypatch.setattr(ot, "time", clock)
    ot.init("example")
    job = ot.start()
    now += 1_000_000_000
    if explicit:
        job.phase("queue")
    now += 2_000_000_000
    if outcome == "load":
        job.phase("load")
        now += 4_000_000_000
    job.finish(error=ValueError() if outcome == "failure" else None)
    ot.shutdown()

    _, spans, metrics = signals(receiver)
    (root,) = [s for s in spans if s.name == "recording"]
    (queued,) = [s for s in spans if s.name == "queue"]
    assert queued.parent_span_id == root.span_id
    assert queued.start_time_unix_nano == root.start_time_unix_nano
    assert queued.end_time_unix_nano - queued.start_time_unix_nano == 3_000_000_000
    assert queued.status.code == (2 if outcome == "failure" else 0)
    if outcome == "load":
        (load,) = [s for s in spans if s.name == "load"]
        assert queued.end_time_unix_nano == load.start_time_unix_nano
        assert load.end_time_unix_nano == root.end_time_unix_nano
    else:
        assert queued.end_time_unix_nano == root.end_time_unix_nano
    duration = [m for m in metrics if m.name == "radio.job.stage.duration"][-1]
    totals = {
        next(a.value.string_value for a in p.attributes if a.key == "radio.phase"): p.sum
        for p in duration.histogram.data_points
    }
    assert totals == ({"queue": 3, "load": 4} if outcome == "load" else {"queue": 3})
    assert sum(totals.values()) == (root.end_time_unix_nano - root.start_time_unix_nano) / 1e9


@pytest.mark.parametrize(
    "sampler",
    [
        "always_off",
        "parentbased_always_off",
        "parentbased_traceidratio",
        "parentbased_always_on",
        "always_on",
    ],
)
def test_worker_obeys_root_sampling_across_processes(receiver, monkeypatch, sampler):
    import json
    import subprocess
    import sys

    monkeypatch.setenv("OTEL_TRACES_SAMPLER", sampler)
    monkeypatch.setenv("OTEL_TRACES_SAMPLER_ARG", "0.5")
    ot.init("example")
    # Supply both ends of the ID range so the ratio case cannot pass by chance.
    from opentelemetry.sdk.trace.id_generator import RandomIdGenerator

    ids = iter([1, 2**128 - 1, 2, 2**128 - 2])
    monkeypatch.setattr(RandomIdGenerator, "generate_trace_id", lambda self: next(ids))
    roots = [ot.start() for _ in range(4)]
    tokens = [root.token for root in roots]
    code = """import json, sys
from airsweeper import telemetry as t
t.init("example", "worker")
for token in json.load(sys.stdin):
    job = t.start(parent=token, kind="worker")
    job.phase("decode")
    job.finish()
t.shutdown()
"""
    subprocess.run(
        [sys.executable, "-c", code],
        input=json.dumps(tokens),
        text=True,
        check=True,
        timeout=10,
    )
    for root in roots:
        root.finish()
    ot.shutdown()
    logs, spans, _ = signals(receiver)
    assert len({s.trace_id for s in logs}) == len(tokens)
    selected = {s.trace_id.hex() for s in spans if s.name == "recording"}
    assert {s.trace_id.hex() for s in spans} == selected
    if sampler.endswith("always_off"):
        assert not spans
    elif sampler.endswith("always_on"):
        assert len(selected) == len(tokens)
    else:
        assert 0 < len(selected) < len(tokens)
    for token in tokens:
        trace_id = token["traceId"]
        assert bool(token["traceFlags"] & 1) == (trace_id in selected)
        if trace_id in selected:
            group = [s for s in spans if s.trace_id.hex() == trace_id]
            assert sorted(s.name for s in group) == [
                "decode",
                "queue",
                "queue",
                "recording",
                "worker",
            ]
            (worker,) = [s for s in group if s.name == "worker"]
            assert worker.parent_span_id.hex() == token["spanId"] == worker.links[0].span_id.hex()


def test_signal_specific_endpoint(receiver, monkeypatch):
    import os

    base = os.environ["OTEL_EXPORTER_OTLP_ENDPOINT"]
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT")
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", base + "/custom/traces")
    ot.init("example")
    ot.start().finish()
    ot.shutdown()
    assert {path for path, _ in receiver} == {"/custom/traces"}


def test_processing_phase_and_speed(receiver):
    ot.init("example")
    job = ot.start()
    job.phase("process")
    job.stage("process", 2)
    job.finish(seconds=4)
    ot.shutdown()
    logs, spans, metrics = signals(receiver)
    assert sorted(s.name for s in spans) == ["process", "queue", "recording"]
    phases = {a.value.string_value for r in logs for a in r.attributes if a.key == "radio.phase"}
    assert phases == {"queue", "process"}
    speed = next(m for m in metrics if m.name == "radio.job.speed")
    assert speed.gauge.data_points[0].as_double > 0
    duration = next(m for m in metrics if m.name == "radio.job.stage.duration")
    assert any(
        a.key == "radio.phase" and a.value.string_value == "process" and p.sum == 2
        for p in duration.histogram.data_points
        for a in p.attributes
    )


def test_transcription_queue_counts_and_device_memory(receiver):
    ot.init("radio-transcribe")
    ot.update(calls_done=12, calls_waiting=9, calls_failed=2, speed=3.5, gpu_memory=1048576)
    ot.shutdown()
    _, _, metrics = signals(receiver)
    values = {
        m.name: m.gauge.data_points[-1]
        for m in metrics
        if m.HasField("gauge") and m.gauge.data_points
    }
    assert values["radio.job.calls.done"].as_int == 12
    assert values["radio.job.calls.waiting"].as_int == 9
    assert values["radio.job.calls.failed"].as_int == 2
    assert values["radio.job.speed"].as_double == 3.5
    assert values["radio.job.gpu.memory"].as_int == 1048576


def test_worker_has_no_synthetic_speed(receiver):
    ot.init("example", "worker-1")
    ot.start(kind="worker").finish(seconds=10)
    ot.shutdown()
    logs, _, metrics = signals(receiver)
    assert metrics and "radio.job.speed" not in {m.name for m in metrics}
    assert all(a.key != "radio.speed" for r in logs for a in r.attributes)


def test_dashboard_separates_processes_with_the_same_role():
    import json
    import re
    from pathlib import Path

    path = Path(__file__).parents[1] / "deploy" / "airsweeper-jobs.json"
    panels = json.loads(path.read_text())["spec"]["elements"]
    samples = [
        {
            "radio_program": "example",
            "radio_role": "main",
            "service_instance_id": "alpha",
            "radio_phase": "load",
            "speed": 2,
        },
        {
            "radio_program": "example",
            "radio_role": "main",
            "service_instance_id": "beta",
            "radio_phase": "decode",
            "speed": 7,
        },
    ]
    for panel in ("ov-live-jobs", "job-eta", "job-progress", "hl-heartbeat"):
        data = panels[panel]["spec"]["data"]["spec"]
        # Grafana merges table frames on all shared fields, including the instance.
        common = set(samples[0])
        for entry in data["queries"]:
            query = entry["spec"]["query"]["spec"]
            groups = re.findall(r"max by \(([^)]+)\)", query["expr"])
            assert groups
            for group in groups:
                common.intersection_update(label.strip() for label in group.split(","))
            if query.get("format") != "table":
                assert "{{service_instance_id}}" in query["legendFormat"]
        rows = {
            tuple(sample[label] for label in sorted(common)): (
                sample["radio_phase"],
                sample["speed"],
            )
            for sample in samples
        }
        assert set(rows.values()) == {("load", 2), ("decode", 7)}, panel
        assert common == {"radio_program", "radio_role", "service_instance_id"}
        if data["transformations"]:
            merge, organise = data["transformations"]
            assert merge["group"] == "merge"
            options = organise["spec"]["options"]
            assert options["renameByName"]["service_instance_id"] == "Instance"
            assert not options["excludeByName"].get("service_instance_id")


def test_reader_results(receiver):

    ot.init("example", decoders=["packet-ax25"])
    job = ot.start(kind="worker")
    for version, results in [(1, 2), (1, 3), (2, 0)]:
        job.stage("decode", 0.5, "packet-ax25", version=version, build="a" * 64, results=results)
    job.stage("decode", 1, "other", version="private", build="private", results=-1)
    job.finish()
    ot.shutdown()
    logs, spans, metrics = signals(receiver)
    summaries = [s for s in spans if s.name == "decode"]
    assert len(summaries) == 3
    attrs = [{a.key: a.value for a in s.attributes} for s in summaries]
    assert sorted(
        (
            a["radio.decoder.version"].int_value,
            a["radio.results"].int_value,
            a["radio.duration"].double_value,
        )
        for a in attrs
        if "radio.decoder.version" in a
    ) == [(1, 5, 1.0), (2, 0, 0.5)]
    assert sum(a.get("radio.decoder.build") is not None for a in attrs) == 2
    assert "private" not in str((logs, spans, metrics))
    assert "a" * 64 not in str(metrics)
    assert "radio.decoder.version" not in str(metrics)
    assert sum(r.body.string_value == "reader" and bool(r.trace_id) for r in logs) == 2
    results_metric = next(m for m in metrics if m.name == "radio.job.results")
    assert sum(p.as_int for p in results_metric.sum.data_points) == 5


def test_unavailable_checks_keep_the_reader_summary(receiver):
    ot.init("example", decoders=["counted", "external"])
    job = ot.start(kind="worker")
    job.stage("decode", 1, "counted", passed=0, failed=0, results=0)
    for failed in (1, None, 0):
        job.stage("decode", 1, "external", passed=2, failed=failed, results=2)
    job.finish()
    ot.shutdown()
    logs, spans, metrics = signals(receiver)
    for rows in (
        [s for s in spans if s.name == "decode"],
        [r for r in logs if r.body.string_value == "reader"],
    ):
        attrs = [{a.key: a.value for a in row.attributes} for row in rows]
        by_name = {a["radio.decoder"].string_value: a for a in attrs}
        assert by_name["counted"]["radio.checks.failed"].int_value == 0
        external = by_name["external"]
        assert external["radio.duration"].double_value == 3
        assert external["radio.results"].int_value == 6
        assert external["radio.checks.passed"].int_value == 6
        assert "radio.checks.failed" not in external
    checks = next(m for m in metrics if m.name == "radio.job.checks")
    failed_for = set()
    for point in checks.sum.data_points:
        labels = {a.key: a.value.string_value for a in point.attributes}
        if labels["radio.outcome"] == "failed":
            failed_for.add(labels["radio.decoder"])
    assert failed_for == {"counted"}


def test_reader_metadata_without_results(receiver):

    ot.init("example", decoders=["packet-ax25"])
    job = ot.start(kind="worker")
    job.stage("decode", 1, "packet-ax25", version=0)
    job.stage("decode", 1, "packet-ax25", build="a" * 64)
    job.stage("decode", 1, "packet-ax25", version=1, build="b" * 64)
    job.stage("decode", 1, "packet-ax25")
    job.finish()
    ot.shutdown()
    logs, _, metrics = signals(receiver)
    events = [
        {a.key: a.value for a in record.attributes}
        for record in logs
        if record.body.string_value == "reader"
    ]
    assert len(events) == 3
    assert all("radio.results" not in e for e in events)
    assert {
        (
            e["radio.decoder.version"].int_value if "radio.decoder.version" in e else None,
            e["radio.decoder.build"].string_value if "radio.decoder.build" in e else None,
        )
        for e in events
    } == {(0, None), (None, "a" * 64), (1, "b" * 64)}
    assert all(m.name != "radio.job.results" for m in metrics)


def test_child_totals_include_quiet_runs(receiver):
    ot.init("example")
    job = ot.start()
    for _ in range(100):
        job.child("python", 0.25, 0)
    job.child("python", 2, 1)
    job.child("ffmpeg", 1, 0, restarted=True)
    job.child("ffmpeg", 60, 0)
    job.finish()
    ot.shutdown()
    logs, spans, metrics = signals(receiver)
    events = [
        {a.key: a.value for a in r.attributes} for r in logs if r.body.string_value == "child"
    ]
    assert [e["radio.duration"].double_value for e in events] == [2, 1, 60]
    assert events[1]["radio.restarted"].bool_value
    (root,) = [s for s in spans if s.name == "recording"]
    attrs = {a.key: a.value for a in root.attributes}
    for program, runs, failures, seconds in (("python", 101, 1, 27), ("ffmpeg", 2, 0, 61)):
        prefix = f"radio.child.{program}."
        assert attrs[prefix + "runs"].int_value == runs
        assert attrs[prefix + "failures"].int_value == failures
        assert attrs[prefix + "seconds"].double_value == seconds
    totals = {
        m.name: sum(p.as_int + p.as_double for p in m.sum.data_points)
        for m in metrics
        if m.name.startswith("radio.job.child.")
    }
    assert totals == {
        "radio.job.child.calls": 103,
        "radio.job.child.duration": 88,
        "radio.job.child.restarts": 1,
    }


def test_short_success_still_reports_diagnostics(receiver):
    ot.init("example")
    job = ot.start()
    job.child("python", 0.5, 0, b"Broken pipe\n")
    job.child("python", 0.5, 0, b"private output")
    job.finish()
    ot.shutdown()
    logs, _, _ = signals(receiver)
    assert [
        a.value.string_value
        for r in logs
        if r.body.string_value == "child"
        for a in r.attributes
        if a.key == "radio.stderr"
    ] == ["Broken pipe", "Diagnostic withheld"]
    assert all(b"private output" not in body for _, body in receiver)


def test_progress_heartbeat_and_changes(receiver, monkeypatch):
    from types import SimpleNamespace

    from opentelemetry.sdk.trace import TracerProvider

    now = 0
    monkeypatch.setattr(
        ot, "time", SimpleNamespace(time_ns=lambda: now * 10**9, monotonic=lambda: now)
    )
    provider = TracerProvider(shutdown_on_exit=False)
    sdk = ot._Providers("example", "main", provider, {"logs"})
    span = provider.get_tracer("example").start_span("command", start_time=0)
    sdk.begin(0, "job", span, {}, "command", ot.Job())
    try:
        for tick in range(0, 661, 10):
            now = tick
            sdk.measure(0)
        sdk.consume(now * 10**9, "phase", "job", "decode")
        now += 10
        sdk.measure(0)
        now += 10
        sdk.consume(now * 10**9, "update", None, {"files_done": 1}, None)
        sdk.measure(0)
        now += 10
        sdk.consume(now * 10**9, "update", None, {"calls_done": 2}, None)
        sdk.measure(0)
    finally:
        sdk.close(0)
    logs, _, _ = signals(receiver)
    lines = [r for r in logs if r.body.string_value == "progress"]
    assert [r.time_unix_nano // 10**9 for r in lines] == [0, 300, 600, 660, 680, 690]
    assert any(
        a.key == "radio.phase" and a.value.string_value == "decode" for a in lines[3].attributes
    )


def test_live_reader_and_program_outcomes(receiver):
    import subprocess
    import sys
    import time

    from airsweeper import diagnostics

    ot.init("example", decoders=["packet-ax25"])
    job = ot.start()
    with job.reader("packet-ax25"):
        # The periodic reader must identify a blocked call before it ends.
        deadline = time.monotonic() + 6
        while time.monotonic() < deadline:
            if any(b"radio.job.reader.elapsed" in body for _, body in receiver):
                break
            time.sleep(0.02)
        result = diagnostics.run_program(
            [sys.executable, "-c", "print('secret-argument')"], check=True, capture_output=True
        )
        assert result.stdout.strip() == b"secret-argument"
        diagnostics.pooled(0.1, 0, True)
    job.outcome("packet-ax25", 0)
    with pytest.raises(subprocess.CalledProcessError), job.reader("secret-argument"):
        diagnostics.run_program([sys.executable, "-c", "raise SystemExit(9)"], check=True)
    job.finish()
    ot.shutdown()
    logs, spans, metrics = signals(receiver)
    assert all(b"secret-argument" not in body for _, body in receiver)
    assert all(record.trace_id == spans[0].trace_id for record in logs)
    commands = [
        {a.key: a.value for a in r.attributes} for r in logs if r.body.string_value == "child"
    ]
    assert [c["radio.exit_code"].int_value for c in commands] == [0, 9]
    assert commands[0]["radio.restarted"].bool_value

    def points(name, kind="sum"):
        return [
            p
            for m in metrics
            if m.name == "radio.job." + name
            for p in getattr(m, kind).data_points
        ]

    live = [p.as_double for p in points("reader.elapsed", "gauge")]
    assert max(live) > 0 and live[-1] == 0
    assert sum(p.as_int for p in points("child.calls")) == 3
    assert sum(p.as_int for p in points("child.restarts")) == 1
    assert {
        tuple(
            a.value.string_value
            for a in p.attributes
            if a.key in ("radio.decoder", "radio.outcome")
        )
        for p in points("reader.calls")
    } == {("packet-ax25", "empty"), ("other", "error")}


def test_conversation_counts_only(tmp_path, receiver):
    from airsweeper import cli
    from tests.test_listen_conversations import _calls

    args = _calls(tmp_path, (0, {"source": "private-caller", "destination": "private-target"}))
    assert cli.main(args) == 0
    logs, spans, metrics = signals(receiver)
    assert all(
        b"private-caller" not in body and b"private-target" not in body for _, body in receiver
    )
    (root,) = [s for s in spans if s.name == "command"]
    assert any(s.name == "worker" and s.parent_span_id == root.span_id for s in spans)
    assert any(r.body.string_value == "reader" and r.trace_id == root.trace_id for r in logs)
    assert (
        sum(p.as_int for m in metrics if m.name == "radio.job.results" for p in m.sum.data_points)
        == 1
    )


def test_harvest_read_wait_resets(receiver):
    import time

    ot.init("radio-harvest")
    job = ot.start(kind="worker")
    with job.input_read():
        deadline = time.monotonic() + 6
        while time.monotonic() < deadline:
            if any(b"radio.job.input.wait" in body for _, body in receiver):
                break
            time.sleep(0.02)
    job.finish()
    ot.shutdown()
    _, _, metrics = signals(receiver)
    waits = [
        p.as_double
        for m in metrics
        if m.name == "radio.job.input.wait"
        for p in m.gauge.data_points
    ]
    assert 0 < max(waits) <= job.input_seconds
    assert waits[-1] == 0


def test_cluster_label(receiver, monkeypatch):
    monkeypatch.setenv("AIRSWEEPER_HARVEST_NODE", "left")
    ot.init("radio-harvest")
    ot.update(files_waiting=4)
    ot.shutdown()
    _, _, metrics = signals(receiver)
    waiting = next(metric for metric in metrics if metric.name == "radio.job.files.waiting")
    assert any(
        p.as_int == 4
        and ("radio.node", "left") in {(a.key, a.value.string_value) for a in p.attributes}
        for p in waiting.gauge.data_points
    )


def test_orbcomm_timeout_restarts_without_partial_output(receiver, monkeypatch):
    import subprocess
    from pathlib import Path

    import numpy as np

    from airsweeper import listen_space
    from airsweeper.listen_readers import ReaderError

    attempts = []
    failure = subprocess.TimeoutExpired("satdump", 150)

    def external(argv, **kwargs):
        output = Path(argv[5])
        assert argv[:3] == ["satdump", "pipeline", "orbcomm_stx"]
        assert not list(output.glob("*.frm"))
        attempts.append(Path(argv[4]).read_bytes())
        (output / "partial.frm").write_bytes(b"")
        if len(attempts) != 2:
            raise failure
        return subprocess.CompletedProcess(argv, 0, stdout=b"", stderr=b"")

    iq = np.ones(960, dtype="c8")
    ot.init("example", decoders=["packet-orbcomm"])
    job = ot.start()
    with monkeypatch.context() as patch, job.reader("packet-orbcomm"):
        patch.setattr("airsweeper.listen.decoder._execute", external)
        assert list(listen_space.read(iq, 96000, "orbcomm")) == []
        assert attempts == [iq.tobytes()] * 2
        with pytest.raises(ReaderError):
            list(listen_space.read(iq, 96000, "orbcomm"))
        assert len(attempts) == 8
        failure = subprocess.CalledProcessError(1, "satdump")
        with pytest.raises(ReaderError):
            list(listen_space.read(iq, 96000, "orbcomm"))
        assert len(attempts) == 9
    job.finish()
    ot.shutdown()
    _, _, metrics = signals(receiver)
    assert (
        sum(
            p.as_int
            for m in metrics
            if m.name == "radio.job.child.restarts"
            for p in m.sum.data_points
            if any(
                a.key == "radio.command" and a.value.string_value == "satdump" for a in p.attributes
            )
        )
        == 6
    )


def test_failed_reader_is_named_with_its_class_only(receiver):
    ot.init("example", decoders=["packet-orbcomm"])
    job = ot.start()
    job.reader_failed("packet-orbcomm", "ReaderTimeout")
    job.reader_failed("secret-reader", "secret text")
    job.finish()
    ot.shutdown()
    logs, _, _ = signals(receiver)
    assert all(b"secret" not in body for _, body in receiver)
    failed = [
        {a.key: a.value.string_value for a in r.attributes}
        for r in logs
        if r.body.string_value == "reader_error"
    ]
    assert [(f["radio.decoder"], f["radio.reason"]) for f in failed] == [
        ("packet-orbcomm", "ReaderTimeout"),
        ("other", "Error"),
    ]
