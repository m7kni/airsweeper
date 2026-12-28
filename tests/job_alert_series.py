"""Run explicitly with pytest and either promtool or Docker to evaluate the provisioned PromQL."""

import json
import shutil
import subprocess
from pathlib import Path

NOW = 25 * 3600
HARVEST = 'radio_program="radio-harvest",radio_role="main",service_instance_id="one"'
VIEWER = 'radio_program="airsweeper",radio_role="viewer"'
SLOT = HARVEST + ',radio_slot="1"'


def sample(metric, value, labels=HARVEST, age=0):
    """The last sample is age minutes old. Earlier values are a minute apart."""
    count = len(str(value).split())
    return {
        "series": f"{metric}{{{labels}}}",
        "values": f"_x{NOW // 60 - age - count} {value}",
    }


def test_job_alert_series(tmp_path):
    path = Path(__file__).parents[1] / "deploy" / "airsweeper-alerts.json"
    rules = {
        r["uid"]: r for group in json.loads(path.read_text())["groups"] for r in group["rules"]
    }
    cases = []
    covered = set()

    def check(uid, name, inputs, fires):
        rule = rules["airsweeper-" + uid]
        query, condition = rule["data"]
        assert condition["refId"] == rule["condition"]
        assert condition["model"]["expression"] == f"${query['refId']} > 0"
        assert rule["noDataState"] == "OK"
        covered.add((rule["uid"], fires))
        cases.append(
            {
                "name": f"{uid}: {name}",
                "interval": "1m",
                "input_series": inputs,
                "promql_expr_test": [
                    {
                        "expr": f"count(({query['model']['expr']}) > 0)",
                        "eval_time": "25h",
                        "exp_samples": [{"labels": "{}", "value": 1}] if fires else [],
                    }
                ],
            }
        )

    for name, age, waiting, pause, fires in [
        ("stopped", 15, 3, 0, True),
        ("paused", 15, 3, 1, False),
        ("finished", 15, 0, 0, False),
        ("drained", 15, "3 0", 0, False),
        ("fresh", 1, 3, 0, False),
        ("expired", 70, 3, 0, False),
    ]:
        check(
            "harvest-stopped",
            name,
            [
                sample("radio_job_heartbeat_seconds", NOW - age * 60, age=age),
                sample("radio_job_files_waiting", waiting, age=age),
                sample("radio_job_paused_ratio", pause, age=age),
            ],
            fires,
        )

    for name, age, progress, pause, fires in [
        ("running", 0, NOW - 8000, 0, True),
        ("vanished", 130, NOW - 8000, 0, True),
        ("retired", 15, f"{NOW - 8000} 0", 0, False),
        ("paused", 15, NOW - 8000, "0 1", False),
        ("slow", 0, NOW - 6000, 0, False),
        ("two hours", 0, NOW - 7200, 0, False),
        ("missing pause", 15, NOW - 8000, None, False),
        ("restart", 15, NOW - 8000, 0, False),
    ]:
        inputs = [
            sample("radio_job_heartbeat_seconds", NOW - age * 60, age=age),
            sample("radio_job_worker_last_progress_seconds", progress, SLOT, age),
        ]
        if pause is not None:
            inputs.append(sample("radio_job_paused_ratio", pause, age=age))
        if name == "restart":
            inputs.append(sample("radio_job_heartbeat_seconds", NOW, HARVEST.replace("one", "two")))
        check("worker-stuck", name, inputs, fires)

    for free, fires in [(49_000_000_000, True), (50_000_000_000, False), (51_000_000_000, False)]:
        check("disk-low", str(free), [sample("radio_job_disk_free_bytes", free)], fires)

    for name, ages, fires in [
        ("down", [15], True),
        ("old", [1450], False),
        ("never", [], False),
        ("live", [1], False),
        ("restart", [15, 1], False),
    ]:
        check(
            "viewer-down",
            name,
            [
                sample(
                    "radio_job_heartbeat_seconds",
                    NOW - age * 60,
                    VIEWER + f',service_instance_id="{age}"',
                    age,
                )
                for age in ages
            ],
            fires,
        )

    for name, labels, values, fires in [
        ("rejected", 'http_response_status_code="400"', "1", True),
        ("timeout", 'error_type="timeout"', "1", True),
        ("new failure", 'http_response_status_code="503"', "1 _ _ _ _ _ _ _ _ _ 2", True),
        ("old failure", 'http_response_status_code="503"', "1 _ _ _ _ _ _ _ _ _ 1", False),
        ("success", 'http_response_status_code="200"', "1", False),
        ("no errors", "", "3", False),
    ]:
        check(
            "export-failed",
            name,
            [sample("otel_sdk_exporter_operation_duration_seconds_count", values, labels)],
            fires,
        )
    check("export-failed", "disabled", [], False)

    viewer_api = 'radio_viewer_request_kind="api"'
    failure = viewer_api + ',error_type="internal"'
    for name, labels, values, fires in [
        ("exception", failure, "1", True),
        (
            "server error",
            viewer_api + ',error_type="503",http_response_status_code="503"',
            "1",
            True,
        ),
        ("increased", failure, "1 _ _ _ _ _ _ _ _ _ 2", True),
        ("unchanged", failure, "1 _ _ _ _ _ _ _ _ _ 1", False),
        ("other service", 'error_type="internal"', "1", False),
        ("not found", viewer_api + ',http_response_status_code="404"', "1", False),
        ("cancelled", viewer_api + ',radio_viewer_cancelled="true"', "1", False),
        (
            "healthy",
            'radio_viewer_request_kind="probe",http_response_status_code="200"',
            "1",
            False,
        ),
    ]:
        check(
            "viewer-error",
            name,
            [sample("http_server_request_duration_seconds_count", values, labels)],
            fires,
        )
    check("viewer-error", "never installed", [], False)

    assert covered == {(uid, state) for uid in rules for state in (True, False)}
    fixture = tmp_path / "series.yaml"
    fixture.write_text(json.dumps({"tests": cases}))
    if shutil.which("promtool"):
        subprocess.run(["promtool", "test", "rules", str(fixture)], check=True, timeout=30)
        return

    # Hosted pytest has Docker but no promtool. Give the image only the invented series.
    fixture.chmod(0o644)
    subprocess.run(
        [
            "docker",
            "run",
            "--rm",
            "--network",
            "none",
            "--entrypoint",
            "/bin/promtool",
            "--mount",
            f"type=bind,src={fixture},dst=/series.yaml,readonly",
            "prom/prometheus@sha256:a6f2ddb4d32d78318cb4b13444db5bc15121785be19b74599ae1067a9a20761c",
            "test",
            "rules",
            "/series.yaml",
        ],
        check=True,
        timeout=180,
    )
