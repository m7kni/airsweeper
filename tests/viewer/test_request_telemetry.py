"""Viewer HTTP and PostgreSQL pool signals received as real OTLP on loopback."""

from __future__ import annotations

import asyncio
import os
import socket
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from threading import Event
from time import time_ns

import httpx
import pytest
from psycopg.errors import QueryCanceled
from starlette.responses import JSONResponse, StreamingResponse
from starlette.routing import Route
from starlette.testclient import TestClient

from airsweeper import diagnostics
from airsweeper.viewer import api, create_app, request_telemetry
from tests.test_telemetry import signals
from tests.viewer.test_app import _serving, _until, settings

pytest_plugins = ("tests.test_telemetry",)


def _attributes(record):
    return {a.key: getattr(a.value, a.value.WhichOneof("value")) for a in record.attributes}


@pytest.fixture(autouse=True)
def local_only(monkeypatch):
    for key in tuple(os.environ):
        if key.startswith("OTEL_") or key == "_AIRSWEEPER_PARENT":
            monkeypatch.delenv(key)


def test_viewer_requests_export_only_safe_signals(receiver, monkeypatch, tmp_path):
    monkeypatch.setenv("OTEL_TRACES_SAMPLER", "always_on")

    entered = asyncio.Event()
    first_reading = Event()
    waiting = Event()
    cancelled = Event()
    queries = (
        "secret-query-marker",
        "secret-path-marker",
        "secret-body-marker",
        "secret-error-marker",
    )

    async def echo(request):
        return JSONResponse({"body": await request.json()})

    async def slow(_):
        raise QueryCanceled(queries[3])

    async def lost(request):
        async with request.app.state.db.read():
            pytest.fail("an invented port without a server should not give out a connection")

    async def fail(_):
        raise ValueError(queries[3])

    async def stream(_):
        async def output():
            yield b"first"
            await asyncio.sleep(0.02)
            yield b"last"

        return StreamingResponse(output())

    async def overlap(request):
        match request.path_params["number"]:
            case 1:
                first_reading.set()
                await asyncio.wait_for(entered.wait(), 3)
            case 2:
                entered.set()
            case _:
                waiting.set()
                try:
                    await asyncio.sleep(20)
                finally:
                    cancelled.set()
        return JSONResponse({})

    routes = [
        *api.discover(),
        Route("/invented/{id}", echo, methods=["POST"]),
        Route("/slow", slow),
        Route("/lost", lost),
        Route("/fail", fail),
        Route("/stream", stream),
        Route("/overlap/{number:int}", overlap),
    ]
    monkeypatch.setattr(api, "discover", lambda: routes)
    with socket.socket() as unavailable:
        # Keep the port reserved but not listening, so it cannot be a real service.
        unavailable.bind(("127.0.0.1", 0))
        dsn = f"host=127.0.0.1 port={unavailable.getsockname()[1]} user=example dbname=example"
        with (
            diagnostics.command("viewer"),
            _serving(create_app(settings(tmp_path, dsn=dsn))) as port,
        ):
            origin = f"http://127.0.0.1:{port}"
            with httpx.Client(
                base_url=origin, timeout=8, trust_env=False, headers={"connection": "close"}
            ) as client:
                reply = client.post(
                    f"/api/v1/invented/{queries[1]}?search={queries[0]}",
                    json=queries[2],
                    headers={"origin": origin},
                )
                assert reply.status_code == 200
                for path, status in (
                    ("/api/v1/unknown-" + queries[1], 404),
                    ("/api/v1/slow", 504),
                    ("/api/v1/lost", 503),
                    ("/api/v1/fail", 500),
                    ("/api/v1/stream", 200),
                    ("/healthz", 200),
                    ("/", 200),
                ):
                    assert client.get(path).status_code == status, path
                with ThreadPoolExecutor(max_workers=2) as browser:
                    first = browser.submit(client.get, "/api/v1/overlap/1")
                    assert first_reading.wait(3), "the first read did not start"
                    assert client.get("/api/v1/overlap/2").status_code == 200
                    assert first.result(timeout=5).status_code == 200

            with socket.create_connection(("127.0.0.1", port), timeout=3) as browser:
                browser.sendall(b"GET /api/v1/overlap/3 HTTP/1.1\r\nHost: localhost\r\n\r\n")
                assert waiting.wait(3), "the request was not reading before the client dropped"
            assert cancelled.wait(3), "the dropped request did not stop its read"

    for marker in queries:
        assert all(marker.encode() not in body for _, body in receiver)
    logs, spans, metrics = signals(receiver)
    (process,) = [span for span in spans if span.name == "command"]
    spans = [span for span in spans if span.kind == span.SPAN_KIND_SERVER]
    assert len(spans) == len({s.trace_id for s in spans}) == 9
    for span in spans:
        (link,) = span.links
        assert (link.trace_id, link.span_id) == (process.trace_id, process.span_id)
        assert span.trace_id != process.trace_id and not span.parent_span_id

    point_names = (
        "http.server.request.duration",
        "radio.viewer.response.first_byte.duration",
        "radio.viewer.response.stream.duration",
        "db.client.connection.wait_time",
    )

    def points(name):
        # The shared reader exports cumulative data. Compare the latest point per label set.
        latest = {}
        for metric in metrics:
            if metric.name == name:
                for point in metric.histogram.data_points:
                    key = tuple(sorted(_attributes(point).items()))
                    if key not in latest or point.time_unix_nano >= latest[key].time_unix_nano:
                        latest[key] = point
        return list(latest.values())

    duration, first, stream, wait = map(points, point_names)
    for name, status, code in (
        ("POST /api/v1/invented/{id}", 200, None),
        ("GET", 404, None),
        ("GET /api/v1/slow", 504, "too_slow"),
        ("GET /api/v1/lost", 503, "database_unavailable"),
        ("GET /api/v1/fail", 500, "internal"),
    ):
        (span,) = (s for s in spans if s.name == name)
        attrs = _attributes(span)
        assert attrs["http.response.status_code"] == status and attrs.get("error.type") == code
        assert span.status.code == (
            span.status.STATUS_CODE_ERROR if code else span.status.STATUS_CODE_UNSET
        )
        (point,) = (p for p in duration if _attributes(p) == attrs)
        assert point.count == 1
        assert point.sum == pytest.approx(
            (span.end_time_unix_nano - span.start_time_unix_nano) / 1e9, abs=1e-9
        )

    assert {_attributes(p)["radio.viewer.request.kind"] for p in duration} == {
        "api",
        "probe",
        "static",
    }
    (dropped,) = [s for s in spans if _attributes(s).get("radio.viewer.cancelled")]
    assert dropped.name == "GET /api/v1/overlap/{number}"
    assert (
        "error.type" not in _attributes(dropped)
        and dropped.status.code == dropped.status.STATUS_CODE_UNSET
    )
    a, b = sorted(
        (s for s in spans if s.name == dropped.name and s != dropped),
        key=lambda s: s.start_time_unix_nano,
    )
    assert a.start_time_unix_nano < b.start_time_unix_nano < a.end_time_unix_nano

    (failure,) = [r for r in logs if r.event_name == "radio.viewer.request.failure"]
    (failed,) = [s for s in spans if s.name == "GET /api/v1/fail"]
    assert (failure.trace_id, failure.span_id) == (failed.trace_id, failed.span_id)
    attrs = _attributes(failure)
    assert attrs["exception.type"] == "ValueError"
    assert "in fail" in attrs["exception.stacktrace"]
    (first_byte,) = [p for p in first if _attributes(p).get("http.route") == "/api/v1/stream"]
    (stream_length,) = stream
    assert stream_length.count == first_byte.count == 1 and stream_length.sum >= 0.015
    (failed_wait,) = wait
    assert _attributes(failed_wait) == {"db.client.connection.pool.name": "read"}
    assert failed_wait.count == 1 and failed_wait.sum > 0
    for name in (
        "db.client.connection.pending_requests",
        "radio.viewer.db.pool.size",
        "db.client.connection.timeouts",
    ):
        assert [metric for metric in metrics if metric.name == name], name


@pytest.mark.parametrize("status", [200, 500], ids=["stream", "error"])
def test_viewer_request_duration_matches_span_to_the_nanosecond(
    receiver, monkeypatch, tmp_path, status
):
    monkeypatch.setenv("OTEL_TRACES_SAMPLER", "always_on")
    now = 1_000_000_000
    first_ns, total_ns = 1_000_003, 42_000_001
    # A float clock makes this interval land just below its true nanosecond count.
    monkeypatch.setattr(request_telemetry, "monotonic", lambda: now / 1_000_000_000, raising=False)
    monkeypatch.setattr(request_telemetry, "monotonic_ns", lambda: now, raising=False)

    async def timed(_):
        nonlocal now
        if status == 500:
            now += total_ns
            raise ValueError("invented error")

        async def output():
            nonlocal now
            now += first_ns
            yield b"first"
            now += total_ns - first_ns
            yield b"last"

        return StreamingResponse(output())

    monkeypatch.setattr(api, "discover", lambda: [Route("/timed", timed)])
    with socket.socket() as unavailable:
        # No database is needed. Reserve a port so the pool cannot find a real service.
        unavailable.bind(("127.0.0.1", 0))
        dsn = f"host=127.0.0.1 port={unavailable.getsockname()[1]} user=example dbname=example"
        with (
            diagnostics.command("viewer"),
            TestClient(
                create_app(settings(tmp_path, dsn=dsn)),
                "http://localhost",
                raise_server_exceptions=False,
            ) as client,
        ):
            reply = client.get("/api/v1/timed")
            assert reply.status_code == status
            if status == 200:
                assert reply.content == b"firstlast"

    _, spans, metrics = signals(receiver)
    (span,) = (s for s in spans if s.name == "GET /api/v1/timed")
    attrs = _attributes(span)

    def duration(name):
        point = max(
            (
                p
                for metric in metrics
                if metric.name == name
                for p in metric.histogram.data_points
                if _attributes(p) == attrs
            ),
            key=lambda p: p.time_unix_nano,
        )
        assert point.count == 1
        return point.sum

    took = duration("http.server.request.duration")
    span_ns = span.end_time_unix_nano - span.start_time_unix_nano
    assert span_ns == round(took * 1_000_000_000), (
        "request span and histogram disagree at the nanosecond boundary"
    )
    assert took == total_ns / 1_000_000_000
    if status == 200:
        assert duration("radio.viewer.response.first_byte.duration") == first_ns / 1_000_000_000
        assert duration("radio.viewer.response.stream.duration") == (
            (total_ns - first_ns) / 1_000_000_000
        )


def test_viewer_contract_with_telemetry_enabled(receiver, tmp_path):
    with (
        diagnostics.command("viewer"),
        TestClient(create_app(settings(tmp_path)), "http://localhost") as client,
    ):
        assert client.get("/api/v1/openapi.json").status_code == 200
    assert any(span.name == "GET /api/v1/openapi.json" for span in signals(receiver)[1])


def _listening(port):
    with socket.socket() as client:
        client.settimeout(0.25)
        return client.connect_ex(("127.0.0.1", port)) == 0


@contextmanager
def _viewer(tmp_path, code):
    with socket.socket() as reserve:
        reserve.bind(("127.0.0.1", 0))
        port = reserve.getsockname()[1]
    settings(tmp_path, f"port = {port}")
    output = tmp_path / "viewer.log"
    args = ["viewer", "--config", str(tmp_path / "settings.toml"), "--data", str(tmp_path)]
    env = os.environ | {"HOME": str(tmp_path), "AIRSWEEPER_LISTEN": "127.0.0.1"}
    with (
        output.open("w") as log,
        subprocess.Popen(
            [sys.executable, "-c", code, *args],
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
            env=env,
            cwd=tmp_path,
        ) as proc,
    ):

        def started():
            assert proc.poll() is None, output.read_text()
            return _listening(port)

        try:
            _until(started, seconds=10)
            yield proc, port
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)


def test_viewer_cli_flushes_pending_requests(receiver, monkeypatch, tmp_path):
    monkeypatch.setenv("OTEL_TRACES_SAMPLER", "always_on")
    (tmp_path / "invented.py").write_text("""
import asyncio
from pathlib import Path
from starlette.responses import StreamingResponse
from starlette.routing import Route

async def last(_):
    async def stream():
        yield b"first"
        async with asyncio.timeout(8):
            while not Path("release").exists():
                await asyncio.sleep(0.01)
        yield b"last"
    return StreamingResponse(stream())

routes = [Route("/last", last)]
""")
    code = """import sys
from airsweeper.cli import main
from airsweeper.viewer import api
api.__path__ = [*api.__path__, '.']
raise SystemExit(main(sys.argv[1:]))
"""
    with _viewer(tmp_path, code) as (proc, port):
        with (
            httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=5, trust_env=False) as client,
            client.stream("GET", "/api/v1/last") as reply,
        ):
            assert reply.status_code == 200
            chunks = reply.iter_bytes()
            assert next(chunks) == b"first"
            stopping = time_ns()
            proc.terminate()
            _until(lambda: not _listening(port), seconds=3)
            assert proc.poll() is None, "viewer stopped before finishing its active response"
            (tmp_path / "release").touch()
            assert b"".join(chunks) == b"last"
        assert proc.wait(timeout=5) == 0
    _, spans, metrics = signals(receiver)
    late = [s for s in spans if s.name == "GET /api/v1/last"]
    assert len(late) == 1, "CLI did not export its final request span after SIGTERM"
    assert late[0].start_time_unix_nano < stopping < late[0].end_time_unix_nano
    assert not _attributes(late[0]).get("radio.viewer.cancelled")
    assert any(
        point.count == 1 and _attributes(point).get("http.route") == "/api/v1/last"
        for metric in metrics
        if metric.name == "http.server.request.duration"
        for point in metric.histogram.data_points
    ), "CLI did not flush its final request duration after SIGTERM"


def test_viewer_without_endpoint_does_not_import_otel(tmp_path):
    code = """import sys
from airsweeper.cli import main
code = main(sys.argv[1:])
assert not any(m == 'opentelemetry' or m.startswith('opentelemetry.') for m in sys.modules)
raise SystemExit(code)
"""
    with _viewer(tmp_path, code) as (proc, port):
        with httpx.Client(
            base_url=f"http://127.0.0.1:{port}", timeout=5, trust_env=False
        ) as client:
            assert client.get("/api/v1/openapi.json").status_code == 200
        proc.terminate()
        assert proc.wait(timeout=5) == 0, (tmp_path / "viewer.log").read_text()
