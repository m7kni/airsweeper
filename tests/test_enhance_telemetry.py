"""Check the CLI and its real isolated child with invented inputs and an OTLP sink."""

import json
import sys

import pytest

from airsweeper import cli
from tests.test_listen_service_telemetry import attributes, metric_points
from tests.test_telemetry import signals

pytest_plugins = ("tests.test_listen_enhance", "tests.test_listen_service_telemetry")


@pytest.mark.parametrize("good,bad", [(0, 0), (2, 0), (1, 1), (0, 2)])
def test_enhance_telemetry_preserves_outputs(
    tmp_path, model, local_otlp, monkeypatch, capfd, good, bad
):
    child = tmp_path / "python"
    child.write_text(
        f"#!{sys.executable}\n"
        + """\
import pathlib
import runpy
import sys
from types import SimpleNamespace

class Samples(list):
    ndim = 1

def read(stream, dtype):
    if stream.read() == b"invented-invalid":
        raise ValueError("error-body-marker")
    return Samples([0.0]), 8000

sys.modules["soundfile"] = SimpleNamespace(
    read=read, write=lambda name, *args, **kwargs: pathlib.Path(name).write_bytes(b"invented-copy"),
)
sys.modules["dpdfnet"] = SimpleNamespace(enhance=lambda data, *args, **kwargs: data)
print("stdout-program-marker")
print("stderr-program-marker", file=sys.stderr)
if len(sys.argv) != 4:
    raise SystemExit("unexpected interpreter arguments")
sys.argv = sys.argv[2:]
runpy.run_path(sys.argv[0], run_name="__main__")
"""
    )
    child.chmod(0o700)

    def run(name):
        folder = tmp_path / name
        folder.mkdir()
        rows = []
        for i in range(good + bad):
            filename = f"private-filename-marker-{i}.mp3"
            (folder / filename).write_bytes(b"invented-good" if i < good else b"invented-invalid")
            rows.append(
                {
                    "mode": "airband-am",
                    "status": "audio",
                    "file": filename,
                    "utc": f"2025-01-01T00:00:0{i}Z",
                    "mhz": 100,
                }
            )
        (folder / "calls.jsonl").write_text("".join(json.dumps(row) + "\n" for row in rows))
        code = cli.main(
            [
                "listen",
                "enhance",
                "--model",
                str(model),
                "--out",
                str(folder),
                "--python",
                str(child),
            ]
        )
        return code, capfd.readouterr(), {p.name: p.read_bytes() for p in folder.glob("*.mp3")}

    with monkeypatch.context() as patch:
        patch.setenv("OTEL_SDK_DISABLED", "true")
        off = run("disabled")
    on = run("enabled")
    assert on == off
    assert on[0] == int(bool(bad))
    assert sum(name.endswith(".listening.mp3") for name in on[2]) == good
    if good + bad:
        assert "stdout-program-marker\n" in on[1].out
        assert "stderr-program-marker\n" in on[1].err
    else:
        assert on[1] == ("No new analogue MP3s\n", "")

    seen = local_otlp
    for metric, expected in [("files.done", good), ("files.errors", bad), ("files.waiting", bad)]:
        points = metric_points(seen, "radio.job." + metric, "gauge")
        assert [attributes(p)["radio.role"] for p in points] == ["enhance"], (
            "missing enhance job telemetry"
        )
        values = [getattr(p, p.WhichOneof("value")) for p in points]
        assert values == [expected]
    calls = metric_points(seen, "radio.job.child.calls", "sum")
    durations = metric_points(seen, "radio.job.child.duration", "sum")
    logs, spans, _ = signals(seen)
    (command,) = [attributes(span) for span in spans if span.name == "command"]
    child_summary = {k: v for k, v in command.items() if k.startswith("radio.child.")}
    if good + bad:
        (call,) = calls
        (duration,) = durations
        for point in (call, duration):
            labels = attributes(point)
            assert labels["radio.role"] == "enhance"
            assert labels["radio.command"] == "python"
        assert attributes(call)["radio.outcome"] == ("error" if bad else "ok")
        assert "radio.outcome" not in attributes(duration)
        assert call.as_int == 1
        assert duration.as_double > 0
        assert child_summary == {
            "radio.child.python.runs": 1,
            "radio.child.python.failures": int(bool(bad)),
            "radio.child.python.seconds": duration.as_double,
        }
    else:
        assert not calls and not durations and not child_summary

    program = [attributes(log) for log in logs if log.body.string_value == "child"]
    if bad:
        (failure,) = program
        assert failure["radio.command"] == "python"
        assert failure["radio.exit_code"] == 1
        assert failure["radio.duration"] > 0
    else:
        # Short successes are visible in the aggregates, not individual logs.
        assert not program
    assert all(b"-marker" not in body for _, body in seen)
