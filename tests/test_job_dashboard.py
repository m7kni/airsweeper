"""Check job panels at the Prometheus sample boundary, without a collector."""

import json
import re
import shutil
import subprocess
from pathlib import Path

_DASHBOARD = Path(__file__).resolve().parents[1] / "deploy" / "airsweeper-jobs.json"


def _job_queries():
    panels = json.loads(_DASHBOARD.read_text())["spec"]["elements"]
    return {
        (name, entry["spec"]["refId"]): query["spec"]["expr"]
        for name, panel in panels.items()
        for entry in panel["spec"]["data"]["spec"]["queries"]
        if (query := entry["spec"]["query"])["group"] == "prometheus"
    }


def _labels(**labels):
    return "{" + ",".join(f'{name}="{value}"' for name, value in labels.items()) + "}"


# Direct gauge panels must preserve the process labels and the measured value.
_GAUGE_PANELS = [
    ("panel-8", "A", "files_waiting", 8),
    ("panel-8", "B", "files_open", 2),
    ("jq-oldest", "A", "queue_oldest_seconds", 45),
    ("hl-paused", "A", "paused_ratio", 1),
    ("hl-claim-health", "A", "crashes", 3),
    ("hl-claim-health", "B", "claims_expired", 2),
    ("hl-claim-health", "C", "files_errors", 1),
    ("hl-disk-free", "A", "disk_free_bytes", 2**30),
    ("hl-load-delay", "A", "load_delay_seconds", 60),
    ("jq-transcribe-calls", "A", "calls_done", 11),
    ("jq-transcribe-calls", "B", "calls_waiting", 5),
    ("jq-transcribe-calls", "C", "calls_failed", 1),
    ("jq-transcribe-gpu", "A", "gpu_memory_bytes", 2**20),
]


def test_viewer_tab_queries():
    tabs = json.loads(_DASHBOARD.read_text())["spec"]["layout"]["spec"]["tabs"]
    panels = {"viewer-rate", "viewer-errors", "viewer-p95", "viewer-pool"}
    viewer = [tab["spec"] for tab in tabs if tab["spec"]["title"] == "Viewer"]
    assert viewer, "Missing Viewer tab"
    items = viewer[0]["layout"]["spec"]["items"]
    assert {item["spec"]["element"]["name"] for item in items} == panels
    queries = _job_queries()
    for panel in panels:
        # Viewer instruments do not carry the job's program label.
        assert "$program" not in queries[panel, "A"]
    assert 'radio_viewer_request_kind="api"' in queries["viewer-rate", "A"]
    assert "error_type" in queries["viewer-errors", "A"]
    assert "http_route" in queries["viewer-p95", "A"]
    assert "db_client_connection_pool_name" in queries["viewer-pool", "A"]


def _viewer_series():
    def series(metric, labels, per_minute):
        values = " ".join(str(per_minute * minute) for minute in range(8, 13))
        return {"series": metric + _labels(**labels), "values": "_ " * 8 + values}

    duration = "http_server_request_duration_seconds"
    api = {"radio_viewer_request_kind": "api", "http_route": "/items/{id}"}
    yield series(duration + "_count", dict(api, http_response_status_code="200"), 45)
    yield series(duration + "_count", dict(api, http_response_status_code="404"), 9)
    yield series(
        duration + "_count", dict(api, error_type="internal", http_response_status_code="500"), 6
    )
    yield series(duration + "_count", {"radio_viewer_request_kind": "probe"}, 120)
    for metric, labels, bound in (
        (duration, api, 1),
        (duration, dict(api, http_route="/list"), 2),
        ("db_client_connection_wait_time_seconds", {"db_client_connection_pool_name": "read"}, 3),
        ("db_client_connection_wait_time_seconds", {"db_client_connection_pool_name": "edit"}, 4),
    ):
        for le in (str(bound), "+Inf"):
            yield series(metric + "_bucket", dict(labels, le=le), 60)


def _sample_series():
    yield from _viewer_series()
    # Two observers see the same queue. Use the newest snapshot, even if its
    # remaining count is lower. A stale active copy must not revive a paused plan.
    for node, plan, paused, done, opened, left, progress, old in (
        ("gold", "shared", 0, 3, 1, 20, 620, True),
        ("green", "shared", 0, 8, 2, 15, 650, False),
        ("gold", "separate", 0, 7, 3, 6, 700, False),
        ("gold", "paused", 0, 10, 2, 30, 680, True),
        ("green", "paused", 1, 10, 2, 30, 680, False),
    ):
        labels = _labels(radio_program="example", radio_node=node, radio_plan=plan)
        for key, value in (
            ("paused_ratio", paused),
            ("passes_done", done),
            ("passes_open", opened),
            ("passes_left", left),
            ("progress_seconds", progress),
            ("files_waiting", left),
            ("seconds_waiting", 2 * left),
            ("finish_seconds", 800 + left),
        ):
            yield {
                "series": "radio_harvest_" + key + labels,
                "values": "_ " * (11 if old else 12) + str(value),
            }
    for instance, finish, waiting in (("alpha", 830, 20), ("beta", 940, 40)):
        labels = _labels(radio_program="local", radio_role="main", service_instance_id=instance)
        for key, value in (("finish_time_seconds", finish), ("seconds_waiting", waiting)):
            yield {"series": "radio_job_" + key + labels, "values": "_ " * 12 + str(value)}
    for key in ("files_waiting", "seconds_waiting", "finish_time_seconds"):
        yield {
            "series": "radio_job_" + key + _labels(radio_program="example", radio_node="green"),
            "values": "_ " * 12 + "999",
        }
    # The short worker exits before its first periodic export. It flushes at 10m,
    # then goes stale. The long worker exports before and within the window.
    hist = "stage_duration_seconds"
    metrics = [
        # Metric, extra labels, short final value, long values at 2m, 7m and 12m.
        ("checks_total", {"radio_outcome": "passed"}, 2, (8, 10, 13)),
        ("checks_total", {"radio_outcome": "failed"}, 1, (2, 3, 4)),
        ("results_total", {}, 1, (5, 6, 8)),
        ("rows_total", {}, 3, (20, 23, 26)),
        (f"{hist}_sum", {}, 4, (4, 5, 7)),
        (f"{hist}_count", {}, 1, (2, 3, 4)),
        (f"{hist}_bucket", {"le": "1"}, 0, (0, 1, 1)),
        (f"{hist}_bucket", {"le": "2"}, 0, (2, 3, 4)),
        (f"{hist}_bucket", {"le": "4"}, 1, (2, 3, 4)),
        (f"{hist}_bucket", {"le": "+Inf"}, 1, (2, 3, 4)),
        (
            "reader_calls_total",
            {"radio_decoder": "example", "radio_outcome": "found"},
            2,
            (1, 2, 4),
        ),
        ("child_calls_total", {"radio_command": "python", "radio_outcome": "error"}, 1, (0, 0, 1)),
        ("child_calls_total", {"radio_command": "python", "radio_outcome": "ok"}, 3, (0, 2, 3)),
        ("child_restarts_total", {"radio_command": "python"}, 1, (2, 2, 2)),
        ("errors_total", {}, 1, (0, 0, 0)),
    ]
    for metric, extra, short, long in metrics:
        for instance, values in (
            ("short", f"_ _ _ _ _ _ _ _ _ _ {short} stale"),
            ("long", "_ _ {} _ _ _ _ {} _ _ _ _ {}".format(*long)),
        ):
            labels = dict(
                extra, radio_program="example", radio_role="worker", service_instance_id=instance
            )
            if metric.startswith(hist) or metric in ("checks_total", "results_total"):
                labels.update(radio_phase="decode", radio_decoder=f"example-{instance}")
            yield {"series": f"radio_job_{metric}" + _labels(**labels), "values": values}
    for _, _, metric, value in _GAUGE_PANELS:
        yield {
            "series": f"radio_job_{metric}" + _labels(radio_program="example", radio_role="main"),
            "values": f"_ _ _ _ _ _ _ _ _ _ _ _ {value}",
        }
    for instance, age in (("first", 8), ("second", 23)):
        yield {
            "series": "radio_job_reader_elapsed_seconds"
            + _labels(radio_program="example", radio_decoder="dmr", service_instance_id=instance),
            "values": f"_ _ _ _ _ _ _ _ _ _ _ _ {age}",
        }
    for slot, progress in (("1", 650), ("2", 0)):
        yield {
            "series": "radio_job_worker_last_progress_seconds"
            + _labels(radio_program="example", radio_role="main", radio_slot=slot),
            "values": f"_ _ _ _ _ _ _ _ _ _ _ _ {progress}",
        }
    for outcome in ("passed", "failed"):
        yield {
            "series": "radio_job_checks_total"
            + _labels(radio_program="zero-checks", radio_outcome=outcome),
            "values": "_ _ _ _ _ _ _ _ _ _ 0 stale",
        }

    # SDK counters have resource labels, not the dashboard's Program label.
    for metric, labels, value in [
        ("exporter_operation_duration_seconds_count", {"http_response_status_code": "400"}, 2),
        ("exporter_operation_duration_seconds_count", {"error_type": "Timeout"}, 3),
        ("exporter_operation_duration_seconds_count", {}, 50),
        ("processor_span_processed_total", {"error_type": "queue_full"}, 8),
        ("processor_span_processed_total", {}, 100),
        ("processor_log_processed_total", {"error_type": "queue_full"}, 9),
    ]:
        if metric.startswith("exporter"):
            labels["otel_component_type"] = "otlp_http_span_exporter"
        for namespace in ("airsweeper", "unrelated"):
            yield {
                "series": "otel_sdk_"
                + metric
                + _labels(
                    service_namespace=namespace,
                    service_name="job",
                    service_instance_id="short",
                    **labels,
                ),
                "values": f"_ _ _ _ _ _ _ _ _ _ _ _ {value}",
            }


def _prometheus_cases(queries):
    def case(panel, samples, ref="A", program="example"):
        expr = re.sub(
            r"\$(\w+)",
            lambda match: {"program": program, "__range": "10m", "__rate_interval": "10m"}[
                match[1]
            ],
            queries[panel, ref],
        )
        return {
            "expr": expr,
            "eval_time": "12m",
            "exp_samples": [{"labels": labels, "value": value} for labels, value in samples],
        }

    def decoders(short, long):
        return [
            (_labels(radio_decoder="example-short"), short),
            (_labels(radio_decoder="example-long"), long),
        ]

    sdk = {"service_name": "job", "service_instance_id": "short"}
    main = _labels(radio_program="example", radio_role="main")
    phase = _labels(radio_phase="decode")
    alpha = _labels(radio_program="local", radio_role="main", service_instance_id="alpha")
    beta = _labels(radio_program="local", radio_role="main", service_instance_id="beta")
    shared = _labels(radio_program="example", radio_plan="shared")
    separate = _labels(radio_program="example", radio_plan="separate")
    stage_times = [
        (_labels(radio_program="example", radio_phase="decode", radio_decoder=decoder), value)
        for decoder, value in (("example-short", 4), ("example-long", 3))
    ]
    rows = [
        (_labels(radio_program="example", radio_role="worker", service_instance_id=instance), value)
        for instance, value in (("short", 3), ("long", 6))
    ]
    outcomes = [
        (_labels(radio_outcome="passed"), 7 / 600),
        (_labels(radio_outcome="failed"), 3 / 600),
    ]
    buckets = [(_labels(le=le), value) for le, value in (("1", 1), ("2", 2), ("4", 3), ("+Inf", 3))]
    table = [("A", 3, 7), ("B", 2, 5), ("C", 1, 2), ("D", 1 / 3, 2 / 7), ("E", 4, 1.5), ("F", 1, 3)]
    return [case("st-decoder-table", decoders(short, long), ref) for ref, short, long in table] + [
        case("hl-delivery", [(_labels(**sdk, otel_component_type="otlp_http_span_exporter"), 5)]),
        case("hl-delivery", [(_labels(**sdk), 8)], "B"),
        case("hl-delivery", [(_labels(**sdk), 9)], "C"),
        case("ov-files-waiting", [("{}", 29)]),
        case("ov-input-remaining", [("{}", 42)]),
        case("ov-eta", [("{}", 815000)]),
        case("ov-eta", [("{}", 940000)], program="local"),
        case("ov-eta", [("{}", 940000)], program=".*"),
        case("job-eta", [(alpha, 830000), (beta, 940000)], program="local"),
        case("job-eta", [(alpha, 110), (beta, 220)], "B", program="local"),
        case("job-eta", [(alpha, 20), (beta, 40)], "C", program="local"),
        case("harvest-eta", [(shared, 815000), (separate, 806000)]),
        case("harvest-eta", [(shared, 95), (separate, 86)], "B"),
        case("harvest-eta", [(shared, 30), (separate, 12)], "C"),
        case("harvest-passes", [("{}", 15)]),
        case("harvest-passes", [("{}", 5)], "B"),
        case("harvest-passes", [("{}", 21)], "C"),
        case(
            "harvest-progress",
            [(_labels(radio_plan="shared"), 70), (_labels(radio_plan="separate"), 20)],
        ),
        case("viewer-rate", [("{}", 1)]),
        case("viewer-errors", [(_labels(error_type="internal"), 0.1)]),
        case(
            "viewer-p95",
            [(_labels(http_route="/items/{id}"), 0.95), (_labels(http_route="/list"), 1.9)],
        ),
        case(
            "viewer-pool",
            [
                (_labels(db_client_connection_pool_name="read"), 2.85),
                (_labels(db_client_connection_pool_name="edit"), 3.8),
            ],
        ),
        case("ov-check-fail", [("{}", 0.3)]),
        case("ov-check-fail", [], program="zero-checks"),
        case("panel-12", stage_times),
        case("panel-15", rows),
        case("st-checks-outcome", outcomes),
        case("st-decoder-fail", decoders(1 / 3, 2 / 7)),
        case("st-heatmap", buckets),
        case("st-p95", [(phase, 3.7)]),
        case("st-phase-time", [(phase, 7)]),
        case("st-rows-rate", [(labels, value / 600) for labels, value in rows]),
        case(
            "hl-worker-progress",
            [(_labels(radio_program="example", radio_role="main", radio_slot="1"), 70)],
        ),
        case(
            "st-reader-calls",
            [(_labels(radio_program="example", radio_decoder="example", radio_outcome="found"), 5)],
        ),
        case("hl-child-faults", [(_labels(radio_program="example", radio_command="python"), 2)]),
        case(
            "hl-child-faults", [(_labels(radio_program="example", radio_command="python"), 1)], "B"
        ),
        case("hl-job-errors", [(_labels(radio_program="example"), 1)]),
        case("st-reader-elapsed", [(_labels(radio_program="example", radio_decoder="dmr"), 23)]),
        *[
            case(
                panel,
                [(f"radio_job_{metric}" + main, value)]
                + (
                    [
                        (
                            "radio_job_files_waiting"
                            + _labels(radio_program="example", radio_node="green"),
                            999,
                        )
                    ]
                    if metric == "files_waiting"
                    else []
                ),
                ref,
            )
            for panel, ref, metric, value in _GAUGE_PANELS
        ],
    ]


def check_prometheus(tmp_path):
    """Run every affected panel in the real engine when promtool is available."""
    fixture = tmp_path / "job-queries.json"
    fixture.write_text(
        json.dumps(
            {
                "fuzzy_compare": True,
                "tests": [
                    {
                        "interval": "1m",
                        "input_series": list(_sample_series()),
                        "promql_expr_test": _prometheus_cases(_job_queries()),
                    }
                ],
            }
        )
    )
    result = subprocess.run(
        ["promtool", "test", "rules", str(fixture)],
        capture_output=True,
        text=True,
        check=False,
        timeout=15,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_job_dashboard_delivery():
    dashboard = json.loads(_DASHBOARD.read_text())["spec"]
    tabs = dashboard["layout"]["spec"]["tabs"]
    health = next(tab["spec"] for tab in tabs if tab["spec"]["title"] == "Health and telemetry")
    panels = [item["spec"]["element"]["name"] for item in health["layout"]["spec"]["items"]]
    assert "hl-delivery" in panels, "Missing SDK delivery counts beside local loss"
    assert panels.index("hl-delivery") == panels.index("panel-17") + 1
    queries = _job_queries()
    for ref in "ABC":
        expr = queries["hl-delivery", ref]
        assert 'service_namespace="airsweeper"' in expr and "$program" not in expr


def test_job_dashboard_counts_single_sample_series(tmp_path):
    # The hosted Python proof job has no promtool. Keep an always-on guard for
    # the known lossy operators, and check actual values with the engine locally.
    spec = json.loads(_DASHBOARD.read_text())["spec"]
    tab = next(
        tab["spec"]
        for tab in spec["layout"]["spec"]["tabs"]
        if tab["spec"]["title"] == "Machines, passes and recorders"
    )
    assert "harvest-eta" in {
        item["spec"]["element"]["name"] for item in tab["layout"]["spec"]["items"]
    }, "missing separate active plan estimates"
    for panel in ("ov-files-waiting", "ov-input-remaining", "ov-eta", "harvest-eta"):
        expr = _job_queries()[panel, "A"]
        assert "radio_plan" in expr and "radio_harvest_paused_ratio" in expr
    if shutil.which("promtool"):
        check_prometheus(tmp_path)
    lossy = re.compile(
        r"\b(?:increase|rate)\s*\(\s*radio_job_(?:\w+_total|stage_duration_seconds_\w+)\b"
    )
    missing = [
        f"{panel}/{ref}" for (panel, ref), query in _job_queries().items() if lossy.search(query)
    ]
    assert not missing, "Job totals must include single-sample series: " + ", ".join(
        sorted(missing)
    )
