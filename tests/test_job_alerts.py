"""Check the sample alert selectors against metrics sent over OTLP."""

import json
import re
from pathlib import Path

import httpx
from starlette.responses import JSONResponse
from starlette.routing import Route

from airsweeper import diagnostics, telemetry
from airsweeper.viewer import api, create_app
from tests.test_telemetry import signals
from tests.viewer.test_app import _serving, settings

pytest_plugins = ("tests.test_telemetry",)


def test_job_alerts_use_exported_metrics(receiver, monkeypatch, tmp_path):
    monkeypatch.setenv("OTEL_PYTHON_SDK_INTERNAL_METRICS_ENABLED", "true")
    telemetry.init("radio-harvest")
    telemetry.start(kind="command").finish()
    telemetry.update(files_waiting=3, paused=0, worker_idle={1: 9}, free_bytes=123456)
    telemetry.shutdown()

    async def unavailable(_):
        return JSONResponse({}, status_code=503)

    monkeypatch.setattr(api, "discover", lambda: [Route("/invented", unavailable)])
    with (
        diagnostics.command("viewer"),
        _serving(create_app(settings(tmp_path))) as port,
        httpx.Client(base_url=f"http://127.0.0.1:{port}", trust_env=False) as client,
    ):
        assert client.get("/api/v1/invented").status_code == 503
        assert client.get("/healthz").status_code == 200

    _, _, metrics = signals(receiver)
    assert any(
        {"radio.viewer.request.kind", "error.type"} <= {attr.key for attr in point.attributes}
        for metric in metrics
        if metric.name == "http.server.request.duration"
        for point in metric.histogram.data_points
        if point.count
    )
    exported = set()
    for metric in metrics:
        suffix = {"s": "_seconds", "By": "_bytes", "1": "_ratio"}.get(metric.unit, "")
        name = metric.name.replace(".", "_") + suffix
        if metric.HasField("gauge"):
            exported.add(name)
        elif metric.HasField("histogram"):
            exported.add(name + "_count")

    path = Path(__file__).parents[1] / "deploy" / "airsweeper-alerts.json"
    for group in json.loads(path.read_text())["groups"]:
        for rule in group["rules"]:
            required = set()
            for query in rule["data"]:
                if query["datasourceUid"] == "__expr__":
                    continue
                # Remove label matchers, grouping lists and function names. Check
                # bare selectors too, including misspellings of the prefix.
                expr = re.sub(r"\{[^}]*\}|(?:by|ignoring)\s*\([^)]*\)", "", query["model"]["expr"])
                tokens = re.findall(r"\b[a-zA-Z_:][\w:]*\b(?!\s*\()", expr)
                required.update(set(tokens) - {"bool", "and", "unless", "or", "offset"})
            assert required and required <= exported, (rule["title"], required - exported)
