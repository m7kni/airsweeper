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


def _sample_series():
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
    ]
    for metric, extra, short, long in metrics:
        for instance, values in (
            ("short", f"_ _ _ _ _ _ _ _ _ _ {short} stale"),
            ("long", "_ _ {} _ _ _ _ {} _ _ _ _ {}".format(*long)),
        ):
            labels = dict(
                extra, radio_program="example", radio_role="worker", service_instance_id=instance
            )
            if metric != "rows_total":
                labels.update(radio_phase="decode", radio_decoder=f"example-{instance}")
            yield {"series": f"radio_job_{metric}" + _labels(**labels), "values": values}
    for outcome in ("passed", "failed"):
        yield {
            "series": "radio_job_checks_total"
            + _labels(radio_program="zero-checks", radio_outcome=outcome),
            "values": "_ _ _ _ _ _ _ _ _ _ 0 stale",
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

    phase = _labels(radio_phase="decode")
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


def test_job_dashboard_counts_single_sample_series(tmp_path):
    # The hosted Python proof job has no promtool. Keep an always-on guard for
    # the known lossy operators, and check actual values with the engine locally.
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
