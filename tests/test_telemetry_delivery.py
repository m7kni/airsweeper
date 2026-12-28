"""Exercise OTLP HTTP delivery through the telemetry command on loopback."""

import contextlib
import os
import socket
import subprocess
import sys
import threading
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from tests.test_telemetry import signals

_SIGNALS = ("traces", "logs", "metrics")


@pytest.fixture
def receiver():
    behavior = {}
    seen = []
    stop = threading.Event()

    class Sink(BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            delay, status = behavior.get(self.path, (0.0, HTTPStatus.OK))
            if stop.wait(delay):
                return
            if status == HTTPStatus.OK:
                seen.append((self.path, body))
            with contextlib.suppress(BrokenPipeError, ConnectionResetError):
                self.send_response(status)
                self.send_header("Content-Type", "application/x-protobuf")
                self.end_headers()

        def log_message(self, format, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Sink) as server:
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", behavior, seen
        finally:
            stop.set()
            server.shutdown()
            thread.join(timeout=2)


def _telemetry_command(endpoint, **settings):
    env = {key: value for key, value in os.environ.items() if not key.startswith("OTEL_")}
    env.update(
        OTEL_EXPORTER_OTLP_ENDPOINT=endpoint,
        OTEL_TRACES_SAMPLER="always_on",
        NO_PROXY="127.0.0.1",
        **settings,
    )
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "airsweeper.telemetry",
            "--",
            sys.executable,
            "-c",
            "print('synthetic result'); raise SystemExit(7)",
        ],
        env=env,
        capture_output=True,
        check=False,
        timeout=5,
    )
    assert (result.returncode, result.stdout) == (7, b"synthetic result\n")
    return result


@pytest.mark.parametrize("signal_specific", [False, True])
def test_cli_otlp_timeout(receiver, signal_specific):
    endpoint, behavior, seen = receiver
    for signal in _SIGNALS:
        behavior[f"/v1/{signal}"] = (0.4, HTTPStatus.OK)
    settings = {"OTEL_EXPORTER_OTLP_TIMEOUT": "10"}
    if signal_specific:
        settings = {"OTEL_EXPORTER_OTLP_TIMEOUT": "0.25"}
        settings.update({f"OTEL_EXPORTER_OTLP_{s.upper()}_TIMEOUT": "10" for s in _SIGNALS})
    result = _telemetry_command(endpoint, **settings)
    assert b"Failed to export" not in result.stderr, (
        "OTLP export failed with a configured 10 s timeout"
    )
    assert b"Telemetry shutdown timed out" not in result.stderr
    logs, spans, metrics = signals(seen)
    assert logs and any(span.name == "command" for span in spans) and metrics


def test_cli_otlp_failed_export(receiver):
    endpoint, behavior, seen = receiver
    behavior["/v1/traces"] = (0, HTTPStatus.BAD_REQUEST)
    _telemetry_command(
        endpoint,
        OTEL_PYTHON_SDK_INTERNAL_METRICS_ENABLED="true",
        OTEL_METRICS_EXEMPLAR_FILTER="always_on",
    )
    logs, spans, metrics = signals(seen)
    assert logs and not spans
    failed = set()
    for metric in metrics:
        if metric.name == "otel.sdk.exporter.operation.duration":
            for point in metric.histogram.data_points:
                attrs = {a.key: a.value for a in point.attributes}
                if point.count and ("error.type" in attrs or "http.response.status_code" in attrs):
                    failed.add(
                        (
                            attrs["otel.component.type"].string_value,
                            attrs["http.response.status_code"].int_value,
                        )
                    )
    assert failed == {("otlp_http_span_exporter", 400)}
    lost = next(m for m in metrics if m.name == "radio.job.lost")
    assert lost.gauge.data_points[0].as_int == 0
    sdk_payload = str([m for m in metrics if m.name.startswith("otel.sdk.")])
    assert not any(key in sdk_payload for key in ("server.address", "server.port", "exemplars"))


@pytest.mark.parametrize("unreachable", [False, True])
def test_cli_otlp_bounded_shutdown(receiver, unreachable):
    endpoint, behavior, _ = receiver
    with socket.socket() as closed:
        closed.bind(("127.0.0.1", 0))
        if unreachable:
            endpoint = f"http://127.0.0.1:{closed.getsockname()[1]}"
        else:
            for signal in _SIGNALS:
                behavior[f"/v1/{signal}"] = (10, HTTPStatus.OK)
        started = time.monotonic()
        result = _telemetry_command(endpoint, OTEL_EXPORTER_OTLP_TIMEOUT="10")
        # Allow half a second of overhead on top of the cold-start shutdown bound.
        assert time.monotonic() - started < 3
        if not unreachable:
            assert b"Telemetry shutdown timed out" in result.stderr
