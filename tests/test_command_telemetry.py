"""Opt-in diagnostics at the CLI and across the actual analysis worker boundary."""

from __future__ import annotations

import os
import subprocess
import sys

import pytest
from opentelemetry.exporter.otlp.proto.http import trace_exporter
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from airsweeper import bench, cli, diagnostics
from airsweeper.catalogue import Catalogue
from airsweeper.storage import Folder
from airsweeper.synth import generators
from airsweeper.synth.scene import Placement
from tests.helpers import record
from tests.test_telemetry import signals

pytest_plugins = ("tests.test_telemetry",)


@pytest.fixture(autouse=True)
def local_only(monkeypatch):
    for key in tuple(os.environ):
        if key.startswith("OTEL_"):
            monkeypatch.delenv(key)


def test_without_configuration_does_not_import_providers(tmp_path):
    code = """import sys
from airsweeper.cli import main
assert main(["detectors", "--data", sys.argv[1]]) == 0
assert "airsweeper.telemetry" not in sys.modules
assert not any(name.startswith("opentelemetry") for name in sys.modules)
"""
    subprocess.run([sys.executable, "-c", code, str(tmp_path)], timeout=30, check=True)


def test_command_error_without_arguments_or_message(tmp_path, monkeypatch):
    spans = InMemorySpanExporter()
    monkeypatch.setattr(trace_exporter, "OTLPSpanExporter", lambda **kwargs: spans)
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", "http://localhost:1/v1/traces")
    private = tmp_path / "never-export-this"
    assert cli.main(["plan", "--config", str(private)]) == cli.USAGE
    sent = spans.get_finished_spans()
    (command,) = [span for span in sent if span.name == "command"]
    assert not command.status.is_ok
    assert len([e for span in sent for e in span.events if e.name == "exception"]) == 1
    assert all(private.name not in span.to_json() for span in sent)


def _analyse(folder):
    folder.make()
    record(folder.recordings, [Placement(generators()["m17"], 433_200_000, 25.0)], 2.0)[1].close()
    assert cli.main(["analyse", "--once", "--data", str(folder.root)]) == 0
    catalogue = Catalogue(folder.catalogue)
    try:
        return [
            tuple(row)
            for row in catalogue.rows("SELECT type, certainty FROM observation ORDER BY id")
        ]
    finally:
        catalogue.close()


def test_workers_share_recording_and_leave_results_unchanged(receiver, tmp_path, monkeypatch):
    with monkeypatch.context() as before:
        before.setenv("OTEL_SDK_DISABLED", "true")
        expected = _analyse(Folder(tmp_path / "before"))
    assert not receiver
    assert expected and _analyse(Folder(tmp_path / "after")) == expected
    logs, spans, metrics = signals(receiver)
    (root,) = [s for s in spans if s.name == "command"]
    (recording,) = [s for s in spans if s.name == "recording"]
    workers = [s for s in spans if s.name == "worker"]
    assert recording.parent_span_id == root.span_id
    assert len(workers) == 2
    assert all(s.parent_span_id == recording.span_id for s in workers)
    assert {root.trace_id} == {s.trace_id for s in spans} == {r.trace_id for r in logs}
    assert {s.name for s in spans} >= {"transform", "decode", "verify", "write"}
    totals = {a.key: a.value for a in recording.attributes}
    assert totals["radio.child.python.runs"].int_value == 2
    assert totals["radio.child.python.failures"].int_value == 0
    assert any(
        point.as_int > 0
        and any(
            a.key == "radio.decoder" and a.value.string_value == "m17" for a in point.attributes
        )
        for metric in metrics
        if metric.name == "radio.job.checks"
        for point in metric.sum.data_points
    )


def test_loop_traces_link_each_recording_to_process(receiver):
    with diagnostics.command("run"):
        for _ in range(3):
            with (
                diagnostics.operation(None, diagnostics.token()),
                diagnostics.operation(None, diagnostics.token(), "worker"),
            ):
                pass
    _, spans, _ = signals(receiver)
    (process,) = [s for s in spans if s.name == "command"]
    roots = [s for s in spans if s.name == "recording"]
    assert len({s.trace_id for s in roots}) == 3, "recordings shared a trace"
    for root in roots:
        assert not root.parent_span_id and root.trace_id != process.trace_id
        (link,) = root.links
        assert (link.trace_id, link.span_id) == (process.trace_id, process.span_id)
        (worker,) = [s for s in spans if s.trace_id == root.trace_id and s.name == "worker"]
        assert worker.parent_span_id == root.span_id


def test_scheduled_recorder_releases_plan_and_exports_linked_work(receiver, tmp_path, monkeypatch):
    from airsweeper import sources
    from airsweeper.supervise import Supervisor
    from tests.live.test_lock import SETTINGS, in_use

    monkeypatch.setenv("AIRSWEEPER_LOCKS", str(tmp_path / "locks"))
    monkeypatch.setenv(sources.FOUND, "[]")
    monkeypatch.setenv("OTEL_PYTHON_SDK_INTERNAL_METRICS_ENABLED", "true")
    (tmp_path / "config.toml").write_text(SETTINGS)

    def record_only(keeper):
        recorder = keeper.parts[0]
        assert in_use()
        try:
            keeper._look(recorder)
            assert recorder.process and recorder.process.wait(60) == 0
            keeper._look(recorder)
            assert not in_use()
        finally:
            keeper._end()
        return 0

    monkeypatch.setattr(Supervisor, "run", record_only)
    assert cli.main(["run", "--data", str(tmp_path), "--at", "2000-01-01T00:00:00Z"]) == 0
    _, spans, metrics = signals(receiver)
    (supervisor,) = [s for s in spans if s.name == "command" and not s.links]
    (recorder,) = [s for s in spans if s.name == "command" and s.links]
    recordings = [s for s in spans if s.name == "recording"]
    assert (
        recordings
        and len({s.trace_id for s in [supervisor, recorder, *recordings]}) == len(recordings) + 2
    )
    assert recorder.links[0].span_id == supervisor.span_id
    assert all(s.links[0].span_id == recorder.span_id and not s.parent_span_id for s in recordings)
    totals = {a.key: a.value for a in supervisor.attributes}
    assert totals["radio.child.python.runs"].int_value == 1
    assert totals["radio.child.python.failures"].int_value == 0
    assert any(m.name == "otel.sdk.exporter.operation.duration" for m in metrics)


def test_continuous_analysis_samples_independently(receiver, monkeypatch):
    from opentelemetry.sdk.trace.id_generator import RandomIdGenerator

    monkeypatch.setenv("OTEL_TRACES_SAMPLER", "parentbased_traceidratio")
    monkeypatch.setenv("OTEL_TRACES_SAMPLER_ARG", "0.5")
    ids = iter([2**128 - 1, 1, 2**128 - 2])
    monkeypatch.setattr(RandomIdGenerator, "generate_trace_id", lambda self: next(ids))
    with diagnostics.command("analyse"):
        for _ in range(2):
            with diagnostics.operation(None, diagnostics.token()):
                pass
    _, spans, _ = signals(receiver)
    (root,) = [s for s in spans if s.name == "recording"]
    assert int.from_bytes(root.trace_id) == 1
    assert int.from_bytes(root.links[0].trace_id) == 2**128 - 1
    assert not any(s.name == "command" for s in spans)


def test_wrapper_trace_includes_command(receiver, tmp_path):
    command = [sys.executable, "-m", "airsweeper", "detectors", "--data", str(tmp_path)]
    direct = subprocess.run(
        command,
        capture_output=True,
        timeout=30,
        check=True,
        env=os.environ | {"OTEL_SDK_DISABLED": "true"},
    )
    wrapped = subprocess.run(
        [sys.executable, "-m", "airsweeper.telemetry", "--", *command],
        capture_output=True,
        timeout=30,
        check=True,
    )
    assert wrapped.stdout == direct.stdout and wrapped.stdout
    assert wrapped.stderr == direct.stderr
    _, spans, _ = signals(receiver)
    commands = [s for s in spans if s.name == "command"]
    assert len({s.trace_id for s in commands}) == 1, "wrapper lost child context"
    (root,) = [s for s in commands if not s.parent_span_id]
    (child,) = [s for s in commands if s.parent_span_id]
    assert child.parent_span_id == root.span_id


def test_spawned_bench_workers_export_before_exit(receiver):
    with diagnostics.command("bench"):
        done = bench.execute([bench.Task("type", "m17", 25.0, seed) for seed in (4, 7)], jobs=2)
    assert len(done) == 2 and all(item.found for item in done)
    _, spans, _ = signals(receiver)
    (root,) = [s for s in spans if s.name == "command"]
    children = [s for s in spans if s.name == "recording"]
    assert len(children) == 2
    assert all(s.trace_id == root.trace_id and s.parent_span_id == root.span_id for s in children)
