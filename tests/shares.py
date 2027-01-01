"""Split CI work by elapsed time. New files take part without a change to the workflow."""

from __future__ import annotations

import json
import os
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path
from time import perf_counter
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import pytest

# These files and the viewer suite run in full with the search extra and a database.
SEARCH = {
    "test_listen_search",
    "test_listen_conversation_batches",
    "test_call_input",
    "test_call_rebuild",
    "test_leases",
    "test_discovery_finalise",
    "test_harvest_cluster",
    "test_listen_automatic",
    "test_harvest_move_pg",
    "test_harvest_move_repair",
    "test_harvest_evidence",
    "test_export_acceptance",
    "test_harvest_copies",
    "test_harvest_helper_receipt",
    "test_harvest_pass_idle",
    "test_harvest_pass_queue",
    "test_harvest_reporting",
}


# Rounded sums of pytest durations for the longest modules. The numbers affect
# scheduling only. Keep modules not listed here in the rotation.
SECONDS = {
    "tests/live/test_tree.py": 180,
    "tests/test_harvest.py": 170,
    # These four ordinary files exceeded their weights in the slowest 15
    # phases alone. Median phase sums from eight hosted runs, rounded to 5s.
    "tests/detectors/test_timing.py": 180,
    "tests/detectors/test_timing_fast.py": 120,
    "tests/test_long.py": 45,
    "tests/test_rf_health.py": 25,
    "tests/live/test_service.py": 120,
    "tests/test_quiet.py": 100,
    "tests/test_program.py": 95,
    "tests/detectors/test_gen2.py": 90,
    "tests/test_privacy.py": 75,
    "tests/detectors/test_srd.py": 55,
    "tests/test_harvest_long_packets.py": 55,
    "tests/detectors/test_ofdm.py": 55,
    "tests/detectors/test_interference.py": 50,
    # Search integration: median share-cost-v1 total_s per module across
    # five full CI groups (all phases, not just the slowest 15). Round to
    # 5s and keep the 6s fallback for short or unmeasured modules.
    "tests/test_harvest_cluster.py": 20,
    "tests/test_harvest_copies.py": 85,
    "tests/test_harvest_evidence.py": 15,
    "tests/test_harvest_move_pg.py": 60,
    "tests/test_harvest_move_repair.py": 45,
    "tests/test_listen_search.py": 10,
    "tests/viewer/test_alerts.py": 45,
    "tests/viewer/test_analysis.py": 20,
    "tests/viewer/test_app.py": 40,
    "tests/viewer/test_audit_coverage.py": 40,
    "tests/viewer/test_backup.py": 15,
    "tests/viewer/test_bulk_clips.py": 20,
    "tests/viewer/test_calls.py": 55,
    "tests/viewer/test_clip_parents.py": 10,
    "tests/viewer/test_coverage_load.py": 75,
    "tests/viewer/test_data.py": 10,
    "tests/viewer/test_day.py": 20,
    "tests/viewer/test_edit_api.py": 10,
    "tests/viewer/test_edits.py": 45,
    "tests/viewer/test_explained.py": 30,
    "tests/viewer/test_export.py": 210,
    "tests/viewer/test_files.py": 15,
    "tests/viewer/test_follows.py": 40,
    "tests/viewer/test_identities.py": 30,
    "tests/viewer/test_import_order.py": 30,
    "tests/viewer/test_import_sweep.py": 15,
    "tests/viewer/test_items.py": 25,
    "tests/viewer/test_jobs.py": 55,
    "tests/viewer/test_listening.py": 20,
    "tests/viewer/test_live.py": 30,
    "tests/viewer/test_live_ingest.py": 15,
    "tests/viewer/test_meaning.py": 25,
    "tests/viewer/test_media_catalogue.py": 85,
    "tests/viewer/test_migrations.py": 10,
    "tests/viewer/test_openapi.py": 20,
    "tests/viewer/test_positions.py": 10,
    "tests/viewer/test_rds.py": 10,
    "tests/viewer/test_receptions.py": 10,
    "tests/viewer/test_recordings.py": 20,
    "tests/viewer/test_redecode.py": 25,
    "tests/viewer/test_refresh.py": 115,
    "tests/viewer/test_reload_references.py": 15,
    "tests/viewer/test_request_telemetry.py": 10,
    "tests/viewer/test_rules.py": 20,
    "tests/viewer/test_scale.py": 80,
    "tests/viewer/test_search.py": 70,
    "tests/viewer/test_search_paging.py": 60,
    "tests/viewer/test_signal.py": 75,
    "tests/viewer/test_survey_quiet.py": 35,
    "tests/viewer/test_sweep_sources.py": 10,
    "tests/viewer/test_trunked.py": 35,
    "tests/viewer/test_tunings.py": 10,
    "tests/viewer/test_undo.py": 10,
    "tests/viewer/test_unknown.py": 15,
    "tests/viewer/test_unusual.py": 60,
    "tests/viewer/test_work_signals.py": 25,
}


def share(names: list[str], part: str, times: dict[str, int], default: int) -> list[str]:
    """Select a test share, rejecting a split that would leave empty shares."""
    if not re.fullmatch(r"[1-9]/[1-9]", part):
        raise ValueError("share must look like 2/4")
    number, count = map(int, part.split("/"))
    if not number <= count <= len(names):
        raise ValueError("each share must have at least one file")
    return balanced_share(names, number, count, times, default)


def balanced_share(
    names: list[str],
    number: int,
    count: int,
    times: dict[str, int],
    default: int,
    *,
    first_speed: float = 1.0,
) -> list[str]:
    """Give the longest work first to the share with the least projected elapsed time."""
    # Extra shares cannot have any files; do not allocate a slot for each one.
    totals = [0.0] * min(count, len(names))
    chosen = []
    for name in sorted(names, key=lambda n: (-times.get(n, default), n)):
        slot = totals.index(min(totals))
        totals[slot] += times.get(name, default) / (first_speed if slot == 0 else 1)
        if slot + 1 == number:
            chosen.append(name)
    return sorted(chosen)


# Pure unit tests under tests/viewer/ that need neither PostgreSQL nor the search extra.
ORDINARY_VIEWER = {"test_identity_schemes"}


def files(search: bool, part: str) -> list[str]:
    """Select whole modules so module fixtures and all parameter values stay together."""
    tests = Path("tests")
    paths = set(tests.rglob("test_*.py")) | set(tests.rglob("*_test.py"))
    selected = [
        str(p)
        for p in paths
        if (
            p.stem in SEARCH
            or (p.is_relative_to(tests / "viewer") and p.stem not in ORDINARY_VIEWER)
        )
        == search
    ]
    chosen = share(selected, part, SECONDS, 6)
    # xdist takes whole modules for search and short batches for ordinary
    # tests. Start slow modules while other workers still have work.
    return sorted(chosen, key=lambda name: -SECONDS.get(name, 6))


def report_cost(**values: object) -> None:
    """Write machine-readable timings alongside the usual CI diagnostics."""
    # Keep each line in one write when two browser processes share stdout.
    sys.stdout.write("share-cost-v1 " + json.dumps(values, separators=(",", ":")) + "\n")
    sys.stdout.flush()


class _SearchCosts:
    """Collect all phases once on the controller, including reports forwarded by xdist."""

    def __init__(self, selected: list[str]) -> None:
        self.seconds = {path: defaultdict[str, float](float) for path in selected}
        self.counts = {path: Counter[str]() for path in selected}

    def pytest_runtest_logreport(self, report: pytest.TestReport) -> None:
        path = report.nodeid.partition("::")[0]
        if path in self.seconds:
            phase = report.when or "unassigned"
            self.seconds[path][phase] += report.duration
            self.counts[path][phase] += 1

    def report(self) -> None:
        # Empty phase counts distinguish an unreported module from a fast one.
        for path, phases in self.seconds.items():
            report_cost(
                module=path, phase_n=self.counts[path], phase_s=phases, total_s=sum(phases.values())
            )


if __name__ == "__main__":
    import pytest

    database = os.getenv("TEST_PARADEDB") == "1"
    try:
        selected = files(database, sys.argv[1])
    except ValueError as error:
        sys.exit(str(error))
    print(*selected, sep="\n", flush=True)
    args = ["-q", "-rs", "--durations=15", *sys.argv[2:], *selected]
    if not database:
        sys.exit(pytest.main(args))
    # loadfile otherwise replaces the duration order with test count order.
    args.insert(0, "--no-loadscope-reorder")
    costs = _SearchCosts(selected)
    started = perf_counter()
    status = pytest.main(args, plugins=[costs])
    elapsed = perf_counter() - started
    costs.report()
    # Worker times overlap, so the sum of module times is not the wall time.
    report_cost(elapsed_s=elapsed)
    sys.exit(status)
