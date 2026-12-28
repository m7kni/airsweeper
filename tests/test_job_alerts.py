"""Check the sample alert selectors against gauges sent over OTLP."""

import json
import re
from pathlib import Path

from airsweeper import telemetry
from tests.test_telemetry import signals

pytest_plugins = ("tests.test_telemetry",)


def test_job_alerts_use_exported_gauges(receiver):
    telemetry.init("radio-harvest")
    telemetry.update(files_waiting=3, paused=0, worker_idle={1: 9}, free_bytes=123456)
    telemetry.shutdown()
    _, _, metrics = signals(receiver)
    exported = set()
    for metric in metrics:
        if metric.HasField("gauge"):
            suffix = {"s": "_seconds", "By": "_bytes", "1": "_ratio"}.get(metric.unit, "")
            exported.add(metric.name.replace(".", "_") + suffix)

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
                required.update(set(tokens) - {"bool", "and", "unless"})
            assert required and required <= exported, (rule["title"], required - exported)
