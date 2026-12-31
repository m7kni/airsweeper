"""Export the phase of a synthetic recording through the record command."""

import os
import subprocess
import sys

import pytest

from airsweeper import cli
from tests.test_telemetry import signals

pytest_plugins = ("tests.test_telemetry",)


@pytest.fixture(autouse=True)
def local_only(monkeypatch):
    for key in tuple(os.environ):
        if key.startswith("OTEL_"):
            monkeypatch.delenv(key)


def test_record_command_exports_capture_phase(receiver, tmp_path, monkeypatch):
    monkeypatch.delenv("AIRSWEEPER_FOUND", raising=False)
    config = tmp_path / "config.toml"
    config.write_text(
        """
[storage]
reserve_gb = 0

[[radio]]
label = "synthetic"
driver = "synthetic"
gain = 0

[[pass]]
name = "capture"
seconds = 0.01
ranges_mhz = [[28.0, 28.1]]
""",
        encoding="utf-8",
    )
    assert cli.main(["record", "--data", str(tmp_path), "--config", str(config)]) == 0
    logs, spans, metrics = signals(receiver)
    (recording,) = [span for span in spans if span.name == "recording"]
    phases = {
        attr.value.string_value
        for log in logs
        if log.span_id == recording.span_id and log.body.string_value == "phase"
        for attr in log.attributes
        if attr.key == "radio.phase"
    }
    assert phases == {"capture"}, f"recorder phase events: {sorted(phases)}"
    stages = {
        attr.value.string_value
        for metric in metrics
        if metric.name == "radio.job.stage.duration"
        for point in metric.histogram.data_points
        for attr in point.attributes
        if attr.key == "radio.phase"
    }
    assert "capture" in stages and "process" not in stages


@pytest.mark.parametrize("alias", ["ochre", "not/a/name", ""])
def test_record_command_gauges_only_saved_samples(receiver, tmp_path, monkeypatch, alias):
    from airsweeper import sources
    from airsweeper.sigmf import read_meta
    from airsweeper.storage import Folder
    from tests.test_record_loss import Lossy

    monkeypatch.setenv("AIRSWEEPER_RECORDER_NAME", alias)
    monkeypatch.delenv(sources.FOUND, raising=False)
    source = Lossy(((50, 90), (51, 50), (90, 20)))
    monkeypatch.setattr(sources, "open_source", lambda radio: source)
    folder = Folder(tmp_path)
    folder.config.write_text("""[storage]
reserve_gb = 0
[[radio]]
label = "private"
driver = "synthetic"
gain = 0
[[pass]]
name = "capture"
seconds = 0.2
ranges_mhz = [[50.0, 50.1]]
""")
    assert cli.main(["record", "--data", str(tmp_path)]) == 0
    (path,) = folder.recordings.glob("*.sigmf-meta")
    meta = read_meta(path)
    assert source.captures == 3 and meta.samples == 99949 and meta.dropped == 50
    readings = {}
    for metric in signals(receiver)[2]:
        if metric.name.startswith("radio.recorder."):
            for point in metric.gauge.data_points:
                labels = {a.key: a.value.string_value for a in point.attributes}
                assert labels["radio.recorder"] == "ochre"
                assert "private" not in str(point) and meta.name not in str(point)
                readings[metric.name] = getattr(point, point.WhichOneof("value"))
    expected = {
        "radio.recorder.state": 0,
        "radio.recorder.frequency": meta.centre_hz,
        "radio.recorder.sample_rate": 500000,
        "radio.recorder.saved": 99949 / 500000,
        "radio.recorder.bytes": 99949 * 8,
        "radio.recorder.lost": 101,
    }
    assert readings == (expected if alias == "ochre" else {})


def test_telemetry_cli_rejects_record_phase():
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "airsweeper.telemetry",
            "--phase",
            "record",
            "--",
            sys.executable,
            "-c",
            "print('child ran')",
        ],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert result.returncode == 2
    assert "argument --phase: invalid choice: 'record'" in result.stderr
    assert "'capture'" in result.stderr and "'process'" in result.stderr
    assert not result.stdout
