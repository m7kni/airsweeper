"""RF metrics through the CLI; run as a module to replay the readings in Prometheus."""

import json
import os
import re
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

import numpy as np

from airsweeper.synth.scene import mix, write_scene

_SAMPLE = re.compile(
    r'airsweeper_rf_(\w+)(\{radio_slot="[1-9]\d*",slice_slot="[1-9]\d*"\}) (-?[\d.e+-]+)'
)


def _cli(data: Path, export: Path | None, *args: str) -> None:
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("OTEL_", "_AIRSWEEPER_"))
        and key not in {"AIRSWEEPER_RF_HEALTH_DIR", "AIRSWEEPER_FOUND"}
    }
    if export is not None:
        env["AIRSWEEPER_RF_HEALTH_DIR"] = str(export)
    subprocess.run(
        [sys.executable, "-m", "airsweeper", *args, "--data", str(data)],
        env=env | {"HOME": str(data), "OPENBLAS_NUM_THREADS": "1"},
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=45,
        check=True,
    )


def _samples(export: Path) -> dict[tuple[str, str], float]:
    readings = {}
    for path in export.iterdir():
        assert path.suffix == ".prom"
        for line in path.read_text(encoding="ascii").splitlines():
            if re.fullmatch(r"# TYPE airsweeper_rf_\w+ gauge", line):
                continue
            sample = _SAMPLE.fullmatch(line)
            assert sample is not None
            name, labels, value = sample.groups()
            assert (name, labels) not in readings
            readings[name, labels] = float(value)
    return readings


def test_record_and_analyse_export_only_opt_in_numeric_rf_health(tmp_path: Path) -> None:
    data, export = tmp_path / "data", tmp_path / "metrics"
    data.mkdir()
    export.mkdir()
    (data / "config.toml").write_text(
        """
[storage]
reserve_gb = 0

[[radio]]
label = "fixture-radio"
driver = "synthetic"
gain = 0

[[pass]]
name = "fixture-pass"
seconds = 0.45
ranges_mhz = [[28.0, 28.1]]
""",
        encoding="utf-8",
    )
    _cli(data, None, "record")
    assert not list(tmp_path.rglob("*.prom"))
    _cli(data, export, "record")
    captured = _samples(export)
    ((_, labels),) = [key for key in captured if key[0] == "dropped"]
    assert captured.keys() == {("dropped", labels), ("capture_timestamp_seconds", labels)}
    assert captured["dropped", labels] == 0

    # A bad textfile left by an interrupted deployment must not stall future readings.
    (capture_file,) = export.iterdir()
    capture_file.write_text("", encoding="ascii")
    _cli(data, export, "record")
    refreshed = _samples(export)
    assert refreshed.keys() == captured.keys()
    assert refreshed["dropped", labels] == 0
    assert (
        refreshed["capture_timestamp_seconds", labels]
        > captured["capture_timestamp_seconds", labels]
    )

    _cli(data, export, "analyse", "--once")
    measured = _samples(export)
    assert measured.keys() - captured.keys() == {
        ("floor_db", labels),
        ("clip", labels),
        ("overload", labels),
        ("floor_timestamp_seconds", labels),
    }
    assert -100 < measured["floor_db", labels] < -20
    assert measured["clip", labels] == measured["overload", labels] == 0
    assert (
        measured["floor_timestamp_seconds", labels]
        == refreshed["capture_timestamp_seconds", labels]
    )


def _noise_steps(tmp_path: Path) -> tuple[dict[str, float], dict[str, float]]:
    data, export = tmp_path / "data", tmp_path / "metrics"
    recordings = data / "recordings"
    recordings.mkdir(parents=True)
    export.mkdir()
    streams = [("fixture-a", 50_000_000), ("fixture-a", 51_000_000), ("fixture-b", 50_000_000)]
    readings = []
    for batch, (start, steps) in enumerate(
        [("2026-01-01T00:00:00Z", (0, 0, 0)), ("2026-01-01T01:00:00Z", (10, -10, 0))]
    ):
        for slot, ((radio, centre), step) in enumerate(zip(streams, steps, strict=True)):
            iq = mix(
                (), centre, 256_000, 0.45, np.random.default_rng(slot), 0.02 * 10 ** (step / 20)
            )
            if batch and slot == 2:
                # A brief clip does not move the noise floor, but must count as overload.
                iq[: iq.size // 50] = 0.999
            write_scene(
                recordings, f"fixture-{batch}-{slot}", iq, centre, 256_000, radio=radio, start=start
            )
        _cli(data, export, "analyse", "--once")
        readings.append(_samples(export))
    before, after = readings
    first = {labels: value for (metric, labels), value in before.items() if metric == "floor_db"}
    last = {labels: value for (metric, labels), value in after.items() if metric == "floor_db"}
    assert first.keys() == last.keys() and len(last) == 3
    deltas = sorted((last[slot] - first[slot], slot) for slot in last)
    np.testing.assert_allclose([delta for delta, _ in deltas], [-10, 0, 10], atol=0.3)
    for index, (_, slot) in enumerate(deltas):
        assert before["overload", slot] == before["clip", slot] == 0
        if index == 1:
            assert 0.005 < after["clip", slot] < 0.03
            assert after["overload", slot] == 1
        else:
            assert after["overload", slot] == after["clip", slot] == 0

    # A late arrival can be analysed without rolling the live reading back.
    write_scene(
        recordings,
        "fixture-late",
        mix((), 50_000_000, 256_000, 0.45, np.random.default_rng(99)),
        50_000_000,
        256_000,
        radio="fixture-a",
        start="2026-01-01T00:30:00Z",
    )
    _cli(data, export, "analyse", "--once")
    assert _samples(export) == after
    return first, last


def test_rf_noise_floor_distinguishes_both_drifts_and_quiet(tmp_path: Path) -> None:
    _noise_steps(tmp_path)


def _replay_rules(work: Path, before: dict[str, float], after: dict[str, float]) -> None:
    rule_file = Path(__file__).resolve().parents[1] / "deploy/airsweeper-rf-health.rules.yml"
    series: list[dict[str, str]] = []
    alerts: list[dict[str, dict[str, str]]] = []
    for slot, baseline in before.items():
        # Let Prometheus see a baseline visit every 30 minutes, then a new reading at 4h.
        series += [
            {
                "series": "airsweeper_rf_floor_db" + slot,
                "values": f"{baseline}+0x239 {after[slot]}+0x70",
            },
            {
                "series": "airsweeper_rf_floor_timestamp_seconds" + slot,
                "values": " ".join(f"{minute * 60}+0x29" for minute in range(0, 241, 30))
                + " 14400+0x40",
            },
        ]
        if abs(after[slot] - baseline) > 9:
            alerts.append(
                {
                    "exp_labels": dict(re.findall(r'(\w+)="(\d+)"', slot)),
                    "exp_annotations": {
                        "summary": "The RF noise floor has shifted by at least 8 dB"
                    },
                }
            )
    test = work / "rf-alerts.json"
    test.write_text(
        json.dumps(
            {
                "rule_files": [str(rule_file)],
                "evaluation_interval": "1m",
                "tests": [
                    {
                        "interval": "1m",
                        "input_series": series,
                        "alert_rule_test": [
                            {
                                "eval_time": f"{minute}m",
                                "alertname": "AirsweeperRFFloorDrift",
                                "exp_alerts": expected,
                            }
                            for minute, expected in ((239, []), (245, []), (251, alerts), (301, []))
                        ],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    subprocess.run(["promtool", "test", "rules", str(test)], check=True, timeout=20)


if __name__ == "__main__":
    with TemporaryDirectory() as scratch:
        root = Path(scratch)
        (root / "cli").mkdir()
        test_record_and_analyse_export_only_opt_in_numeric_rf_health(root / "cli")
        before, after = _noise_steps(root / "steps")
        _replay_rules(root, before, after)
    print("Synthetic CLI RF metrics and Prometheus alerts passed: +10 dB, -10 dB, quiet, stale")
