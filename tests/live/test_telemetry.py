"""Live HTTP, invented noise and a disposable OTLP receiver on loopback."""

from __future__ import annotations

import os
import re
import socket
from statistics import median
from threading import Event
from time import monotonic

import pytest
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from starlette.testclient import TestClient

from airsweeper import diagnostics
from airsweeper.config import load
from airsweeper.live.app import create_app
from airsweeper.live.metrics import Metrics
from airsweeper.live.records import Records
from airsweeper.live.service import Refused, Station
from tests.live.programs import Events
from tests.live.simulated import RADIO_COMMAND, RATE, VOICE_HZ
from tests.live.waiting import until
from tests.test_telemetry import signals
from tests.viewer.test_live import viewer

pytest_plugins = ("tests.test_telemetry",)


@pytest.fixture(autouse=True)
def local_only(monkeypatch):
    for key in tuple(os.environ):
        if key.startswith("OTEL_") or key in ("_AIRSWEEPER_PARENT", "AIRSWEEPER_LIVE_DSN_FILE"):
            monkeypatch.delenv(key)
    monkeypatch.setenv("SIMULATED_NOISE", "1")
    monkeypatch.setenv("OTEL_TRACES_SAMPLER", "always_on")


def enable(bench):
    bench.env.update(
        OTEL_EXPORTER_OTLP_ENDPOINT=os.environ["OTEL_EXPORTER_OTLP_ENDPOINT"],
        OTEL_SDK_DISABLED="false",
    )


def attrs(point):
    return {a.key: getattr(a.value, a.value.WhichOneof("value")) for a in point.attributes}


def points(metrics, name):
    metric = next(m for m in reversed(metrics) if m.name == name)
    return getattr(metric, metric.WhichOneof("data")).data_points


def test_session_refusal_loss_and_delayed_save(receiver, bench):
    enable(bench)
    bench.env["SIMULATED_LOSS"] = "17"
    child = bench.start()
    assert bench.post("/radios/b/record")[0] == 409
    bench.tune("a", 100_012_345)
    name = bench.begin("a", 1)
    # A directory in place of the destination makes the atomic rename fail.
    (bench.folder.recordings / f"{name}.sigmf-data").mkdir()
    until(lambda: bench.recording(name).get("save_note"), what="delayed save")
    assert bench.post("/radios/a/release")[0] == 200
    bench.tune("b", 100_012_345)
    bench.fault("made-up-2", "unplug")
    until(lambda: bench.radio("b")["state"] == "fault", what="lost radio")
    child.terminate()
    child.wait(timeout=10)
    _, _, metrics = signals(receiver)
    opened = points(metrics, "radio.live.open.duration")
    assert {attrs(p)["radio.slot"] for p in opened if p.sum > 0} == {1, 2}
    ended = points(metrics, "radio.live.session.duration")
    assert {(attrs(p)["radio.slot"], attrs(p)["radio.reason"]) for p in ended if p.sum > 0} == {
        (1, "released"),
        (2, "lost"),
    }
    assert attrs(points(metrics, "radio.live.refusals")[0]) == {
        "radio.slot": 2,
        "radio.reason": "not_tuned",
    }
    assert attrs(points(metrics, "radio.live.captures")[0])["radio.outcome"] == "refused"
    assert points(metrics, "radio.live.samples.lost")[0].as_int == 17
    assert points(metrics, "radio.live.save.failures")[0].as_int >= 1
    assert points(metrics, "radio.live.captures.waiting")[0].as_int == 1
    assert points(metrics, "radio.live.oldest.age")[0].as_double > 0


def test_pending_captures_and_final_outcomes(bench, monkeypatch):
    """Both start requests lost the radio after the service allocated their files."""
    for key in ("AIRSWEEPER_LOCKS", "SIMULATED"):
        monkeypatch.setenv(key, bench.env[key])
    config = load(bench.folder.config)
    reader = InMemoryMetricReader()
    provider = MeterProvider(metric_readers=[reader])
    metrics = Metrics(provider.get_meter("capture-test"), config)

    def ready(service):
        service.metrics = metrics

    def values(name):
        data = reader.get_metrics_data()
        assert data is not None
        return [
            point
            for resource in data.resource_metrics
            for scope in resource.scope_metrics
            for metric in scope.metrics
            if metric.name == name
            for point in metric.data.data_points
        ]

    ask, finish = Station._ask, Records.finish
    saving, release = Event(), Event()

    async def interrupted(station, do, **more):
        if do == "record":
            raise Refused("fault", "The radio stopped answering.")
        return await ask(station, do, **more)

    def slow(store, one):
        saving.set()
        assert release.wait(15)
        finish(store, one)

    monkeypatch.setattr(Station, "_ask", interrupted)
    monkeypatch.setattr(Records, "finish", slow)
    app = create_app(bench.folder, config, RADIO_COMMAND, ready)
    try:
        with TestClient(app, "http://localhost", headers={"X-Airsweeper-Viewer": "1"}) as page:
            try:
                for radio in ("a", "b"):
                    path = f"/v1/radios/{radio}"
                    tuned = page.post(f"{path}/tune", json={"hz": VOICE_HZ, "mode": "nfm"})
                    tuned.raise_for_status()
                for radio in ("a", "b"):
                    reply = page.post(f"/v1/radios/{radio}/record", json={"seconds": 1})
                    assert reply.status_code == 409
                assert saving.wait(5)
                active = page.get("/v1/status").json()["recordings"]
                assert [one["state"] for one in active] == ["saving", "saving"]
                waiting = values("radio.live.captures.waiting")[0].value
            finally:
                release.set()
        outcomes = sorted(
            (point.attributes["radio.outcome"], point.value)
            for point in values("radio.live.captures")
        )
        assert (waiting, outcomes) == (2, [("failed", 1), ("failed", 1)])
        assert values("radio.live.captures.waiting")[0].value == 0
        assert sum(p.value for p in values("radio.live.refusals")) == 2
    finally:
        provider.shutdown()


def test_control_trace_and_stream_first_byte(receiver, bench):
    label, plan, hz = "marked-radio", "marked-plan", 100_012_345
    config = bench.folder.config
    config.write_text(
        config.read_text().replace('"a"', f'"{label}"').replace('"plan"', f'"{plan}"')
    )
    enable(bench)
    child = bench.start()
    with (
        diagnostics.command("viewer"),
        viewer(bench.root, f"http://127.0.0.1:{bench.port}") as page,
    ):
        code, tuned = page.ask("POST", f"/radios/{label}/tune", {"hz": hz, "mode": "nfm"})
        assert (code, tuned["state"]) == (200, "listening")
        with Events(page.port, f"/api/v1/live/radios/{label}/events", {}) as events:
            until(lambda: events.of("spectrum"), what="noise spectrum")
        assert page.ask("POST", f"/radios/{label}/release")[0] == 200
        assert page.ask("GET", "/recordings/marked-path")[0] == 404
    child.terminate()
    child.wait(timeout=10)
    logs, spans, metrics = signals(receiver)
    assert logs and spans and metrics
    for marker in (label, plan, "made-up-1", "marked-path", str(bench.root), str(hz)):
        assert all(marker.encode() not in body for _, body in receiver)
    # A frequency sent as a number is binary on the wire.
    assert not re.search(rf"\b{hz}\b", str((logs, spans, metrics)))
    (front,) = [s for s in spans if s.name == "POST /api/v1/live/radios/{radio}/tune"]
    (back,) = [s for s in spans if s.name == "POST /v1/radios/{radio}/tune"]
    assert (back.trace_id, back.parent_span_id) == (front.trace_id, front.span_id)
    assert attrs(back)["http.response.status_code"] == 200
    (stream,) = [s for s in spans if s.name.endswith("/events")]
    assert [e.name for e in stream.events] == ["radio.live.stream.first_byte"]
    assert points(metrics, "radio.live.stream.first_byte.duration")[0].sum > 0


def test_capture_keeps_pace_even_with_stalled_collector(receiver, bench):
    timings = {}
    for mode in ("off", "on", "stalled"):
        with socket.create_server(("127.0.0.1", 0)) as sink:
            if mode != "off":
                enable(bench)
            if mode == "stalled":
                bench.env.update(
                    OTEL_EXPORTER_OTLP_METRICS_ENDPOINT=f"http://127.0.0.1:{sink.getsockname()[1]}/v1/metrics",
                    OTEL_EXPORTER_OTLP_METRICS_TIMEOUT="30",
                )
            child = bench.start()
            bench.tune("a", 100_012_345)
            link = None
            runs = []
            try:
                if mode == "stalled":
                    sink.settimeout(5)
                    link, _ = sink.accept()
                    # The metric exporter must already be waiting when capture begins.
                    link.settimeout(5)
                    with link.makefile("rb") as request:
                        assert request.readline(128).startswith(b"POST /v1/metrics ")
                for _ in range(3):
                    start = monotonic()
                    name = bench.begin("a", 1)
                    result = bench.ended(name)
                    runs.append(monotonic() - start)
                    assert (result["state"], result["dropped"]) == ("complete", 0)
                    assert (
                        bench.folder.recordings / f"{name}.sigmf-data"
                    ).stat().st_size == RATE * 4
            finally:
                if link:
                    link.close()
            timings[mode] = median(runs)
            print(mode, "seconds for one second of noise:", runs)
            assert bench.post("/radios/a/release")[0] == 200
            child.terminate()
            child.wait(timeout=10)
            if mode == "off":
                assert not receiver
            if mode == "on":
                made = points(signals(receiver)[2], "radio.live.captures")
                assert [(attrs(p)["radio.outcome"], p.as_int) for p in made] == [("made", 3)]
    # Allow scheduling, polling and fsync jitter, not a blocked export.
    assert max(timings["on"], timings["stalled"]) <= timings["off"] + 0.5
