"""Read real OTLP exports from invented speech and embedding workloads."""

import fcntl
import json
import os
import sqlite3
import subprocess
from contextlib import closing, suppress
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Event, Thread

import numpy as np
import pytest

from airsweeper import cli, listen_store, listen_transcribe, telemetry
from airsweeper.synth.base import speech
from tests.test_telemetry import signals

pytest_plugins = ("tests.test_telemetry",)

MARKERS = (
    "hidden-route-marker",
    "hidden-input-marker",
    "hidden-reply-marker",
    "hidden-header-marker",
)


@pytest.fixture
def local_otlp(monkeypatch, request):
    for key in tuple(os.environ):
        if key.startswith("OTEL_"):
            monkeypatch.delenv(key)
    return request.getfixturevalue("receiver")


@pytest.fixture
def service():
    replies = []
    requests = []
    stop = Event()

    class Endpoint(BaseHTTPRequestHandler):
        def do_POST(self):
            request = self.rfile.read(int(self.headers["Content-Length"]))
            requests.append((self.path, self.headers, request))
            status, body = replies.pop(0)
            if status is None:
                stop.wait(10)
                return
            self.send_response(status)
            self.end_headers()
            with suppress(BrokenPipeError, ConnectionResetError):
                self.wfile.write(body)

        def log_message(self, format, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Endpoint) as server:
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}/{MARKERS[0]}", replies, requests
        finally:
            stop.set()
            server.shutdown()
            thread.join(timeout=2)


def attributes(point):
    return {a.key: getattr(a.value, a.value.WhichOneof("value")) for a in point.attributes}


def metric_points(seen, name, field):
    # A command may export periodically as well as on shutdown. Its last reading is cumulative.
    _, _, metrics = signals(seen)
    return next((getattr(m, field).data_points for m in reversed(metrics) if m.name == name), [])


def assert_no_payload(seen, requests):
    for _, headers, _ in requests:
        assert all(h not in headers for h in ("traceparent", "tracestate", "baggage"))
    for _, body in seen:
        for marker in MARKERS:
            assert marker.encode() not in body


def test_speech_service_outcomes(tmp_path, monkeypatch, local_otlp, service):
    receiver = local_otlp
    address, replies, requests = service
    db_path = tmp_path / "listen.db"
    config = tmp_path / "speech.toml"
    config.write_text(f'''[speech]
endpoint = "{address}"
model = "first-model"
version = "1"
verifier = "second-model"
verifier_version = "1"
''')
    mp3 = subprocess.run(
        [
            "ffmpeg",
            "-loglevel",
            "error",
            "-f",
            "s16le",
            "-ar",
            "8000",
            "-i",
            "pipe:0",
            "-metadata",
            f"comment={MARKERS[1]}",
            "-f",
            "mp3",
            "pipe:1",
        ],
        input=(speech(np.random.default_rng(3), 24000, 8000) * 20000).astype("<i2").tobytes(),
        capture_output=True,
        check=True,
        timeout=10,
    ).stdout
    rows = []
    for i in range(6):
        name = f"call-{i}.mp3"
        (tmp_path / name).write_bytes(mp3)
        rows.append(
            (
                "calls",
                {
                    "mode": "airband-am",
                    "mhz": 100,
                    "utc": f"2025-01-01T00:00:0{i}Z",
                    "file": name,
                    "status": "audio",
                    "encrypted": False,
                },
            )
        )
    with listen_store.run(db_path, {}) as (db, run):
        listen_store.write(db, run, tmp_path, rows)
    reply = json.dumps(
        {
            "language": "english",
            "segments": [
                {
                    "text": MARKERS[2],
                    "start": 0,
                    "end": 3,
                    "avg_logprob": -0.1,
                    "no_speech_prob": 0.02,
                }
            ],
        }
    ).encode()
    replies.extend(
        [
            (200, reply),
            (200, reply),
            (None, b""),
            (429, b"{}"),
            (503, b"{}"),
            (502, b"{}"),
            (200, MARKERS[2].encode()),
        ]
    )

    # The first reply can arrive before the exporter thread attaches the span
    # processor. Release startup only once that request has returned to speech.
    start_exporters = Event()
    providers = telemetry._Providers

    def delayed_providers(*args):
        start_exporters.wait(5)
        return providers(*args)

    def local_connection(host, port, *, timeout):
        assert timeout > 0
        if len(requests) == 1:
            start_exporters.set()
        return HTTPConnection(host, port, timeout=0.35)

    monkeypatch.setattr(telemetry, "_Providers", delayed_providers)
    monkeypatch.setattr(listen_transcribe, "HTTPConnection", local_connection)
    try:
        assert (
            cli.main(["listen", "transcribe", "--database", str(db_path), "--config", str(config)])
            == 1
        )
    finally:
        start_exporters.set()
    with closing(sqlite3.connect(db_path)) as db:
        assert db.execute(
            "SELECT reason,attempts FROM transcript_failures ORDER BY call"
        ).fetchall() == [
            ("timeout", 1),
            ("http_429", 1),
            ("http_503", 1),
            ("http_502", 1),
            ("invalid_response", 1),
        ]
        assert db.execute("SELECT text FROM transcript_document").fetchall() == [(MARKERS[2],)]
    assert len(requests) == 7 and all(MARKERS[1].encode() in body for _, _, body in requests)
    _, spans, _ = signals(receiver)
    clients = [span for span in spans if span.kind == span.SPAN_KIND_CLIENT]
    assert len(clients) == 7, "expected one CLIENT span per speech request"
    assert sum(attributes(span)["radio.request.role"] == "speech.verify" for span in clients) == 1
    assert {attributes(span)["gen_ai.request.model"] for span in clients} == {
        "first-model",
        "second-model",
    }
    assert all(
        any(span.parent_span_id == parent.span_id for parent in spans if parent.name == "command")
        for span in clients
    )
    points = metric_points(receiver, "http.client.request.duration", "histogram")
    assert {
        (
            attributes(point).get("http.response.status_code"),
            attributes(point).get("error.type"),
        )
        for point in points
    } == {
        (200, None),
        (None, "TimeoutError"),
        (429, "429"),
        (503, "503"),
        (502, "502"),
        (200, "invalid_response"),
    }
    assert sum(point.count for point in points) == 7
    assert all(attributes(point)["http.request.method"] == "POST" for point in points)
    assert all("gen_ai.request.model" not in attributes(point) for point in points)
    outcomes = metric_points(receiver, "radio.transcript.outcomes", "sum")
    assert {attributes(p)["radio.outcome"]: p.as_int for p in outcomes} == {
        "transcribed": 1,
        "timeout": 1,
        "http_4xx": 1,
        "http_5xx": 2,
        "invalid_response": 1,
    }
    assert_no_payload(receiver, requests)


@pytest.mark.parametrize(
    "backend,contention",
    [
        ("http", "lock"),
        ("http", "memory"),
        ("automatic", "lock"),
        ("automatic", "memory"),
        ("automatic", "after_model_deferred"),
    ],
)
def test_speech_gpu_contention_counts_deferred(
    tmp_path, monkeypatch, local_otlp, capsys, backend, contention
):
    lock = tmp_path / "card.lock"
    worker = tmp_path / "invented-model-worker"
    config = tmp_path / "speech.toml"
    endpoint = 'endpoint = "http://127.0.0.1:1/transcribe"\n'
    if backend == "http":
        settings = (
            endpoint
            + 'model = "first"\nversion = "1"\nverifier = "second"\nverifier_version = "1"\n'
        )
    else:
        settings = (
            f'python = "{worker}"\ndirectory = "weights"\nversion = "1"\n'
            '[speech.airband]\nmodel = "specialist"\nversion = "1"\n' + endpoint
        )
    config.write_text(f'[speech]\nbackend = "{backend}"\n{settings}[gpu]\nlock = "{lock}"\n')
    sample = "invented.mp3"
    (tmp_path / sample).write_bytes(b"invented input for the decoder stand-in")
    db_path = tmp_path / "listen.db"
    with listen_store.run(db_path, {}) as (db, run):
        listen_store.write(
            db,
            run,
            tmp_path,
            [
                (
                    "calls",
                    {
                        "mode": "airband-am",
                        "utc": "2025-01-01T00:00:00Z",
                        "frequency_hz": 120000000,
                        "file": sample,
                        "status": "audio",
                        "encrypted": False,
                    },
                )
            ],
        )

    # In the mixed case, the model defers its one row after acquiring the card.
    # The specialist then hits the memory gate before making a request.
    mixed = contention == "after_model_deferred"
    memory = iter([b"16000", b"0"] if mixed else [b"0"] if contention == "memory" else [])

    def check_output(command, **kwargs):
        assert command[0] == "nvidia-smi"
        return next(memory)

    def run_child(command, **kwargs):
        if command[0] == "ffmpeg" and backend == "automatic":
            return subprocess.CompletedProcess(command, 0, stdout=bytes(32000))
        if command[0] == str(worker) and mixed:
            return subprocess.CompletedProcess(command, 75, stdout=b"")
        pytest.fail("unexpected child process")

    def no_request(*args, **kwargs):
        pytest.fail("contention did not block the speech request")

    monkeypatch.setattr(subprocess, "check_output", check_output)
    monkeypatch.setattr(subprocess, "run", run_child)
    monkeypatch.setattr(listen_transcribe, "HTTPConnection", no_request)
    with lock.open("a") as held:
        if contention == "lock":
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert (
            cli.main(
                [
                    "listen",
                    "transcribe",
                    "--database",
                    str(db_path),
                    "--config",
                    str(config),
                    "--call",
                    "1",
                ]
            )
            == 1
        )

    expected = 2 if mixed else 1
    summary = json.loads(capsys.readouterr().out)
    assert summary["deferred"] == expected and not summary.get("failed")
    points = metric_points(local_otlp, "radio.transcript.outcomes", "sum")
    assert {attributes(p)["radio.outcome"]: p.as_int for p in points} == {"deferred": expected}, (
        "contention must count once in the deferred outcome"
    )


@pytest.mark.parametrize("mode", ["sync", "embed"])
def test_search_failure_keeps_class_and_frames(tmp_path, local_otlp, capsys, mode):
    receiver = local_otlp
    source = "--database" if mode == "sync" else "--settings"
    missing = tmp_path / MARKERS[0]
    assert cli.main(["listen", mode, "--dsn-file", str(missing), source, str(missing)]) == 1
    assert capsys.readouterr().err == "search operation failed FileNotFoundError\n"
    logs, _, _ = signals(receiver)
    failure = [attributes(log) for log in logs if log.body.string_value == "failure"]
    assert [a["exception.type"] for a in failure] == ["FileNotFoundError"]
    assert "listen_search.py:" in failure[0]["exception.stacktrace"]
    assert_no_payload(receiver, [])


def test_search_failure_withholds_unsafe_class_name(tmp_path, local_otlp, monkeypatch):
    import psycopg

    dsn = tmp_path / "dsn"
    dsn.write_text("unused")
    dsn.chmod(0o600)
    unsafe_error = type(MARKERS[0], (ValueError,), {})

    def fail(*args, **kwargs):
        raise unsafe_error(MARKERS[2])

    monkeypatch.setattr(psycopg, "connect", fail)
    assert cli.main(["listen", "embed", "--dsn-file", str(dsn), "--settings", str(dsn)]) == 1
    logs, _, _ = signals(local_otlp)
    (failure,) = [attributes(log) for log in logs if log.body.string_value == "failure"]
    assert failure["exception.type"] == "Error"
    assert failure["exception.message"] == "Operation failed"
    assert_no_payload(local_otlp, [])
