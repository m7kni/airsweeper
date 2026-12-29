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
    "test_harvest_cluster",
    "test_listen_automatic",
    "test_harvest_move_pg",
    "test_harvest_move_repair",
    "test_harvest_evidence",
    "test_export_acceptance",
    "test_harvest_copies",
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
    # Search integration: sum reported phases per module in each of four CI
    # runs. Round medians to 5s and keep weights above the 6s fallback. The
    # slowest 15 phases per shard give lower bounds, not full module times.
    "tests/test_harvest_cluster.py": 10,
    "tests/test_harvest_copies.py": 40,
    "tests/test_harvest_move_pg.py": 15,
    "tests/test_harvest_move_repair.py": 15,
    "tests/viewer/test_alerts.py": 15,
    "tests/viewer/test_app.py": 10,
    "tests/viewer/test_audit_coverage.py": 20,
    "tests/viewer/test_calls.py": 10,
    "tests/viewer/test_coverage_load.py": 35,
    "tests/viewer/test_export.py": 85,
    "tests/viewer/test_items.py": 15,
    "tests/viewer/test_jobs.py": 10,
    "tests/viewer/test_live.py": 10,
    "tests/viewer/test_media_catalogue.py": 20,
    "tests/viewer/test_openapi.py": 10,
    "tests/viewer/test_refresh.py": 15,
    "tests/viewer/test_scale.py": 15,
    "tests/viewer/test_search.py": 55,
    "tests/viewer/test_search_paging.py": 10,
    "tests/viewer/test_signal.py": 15,
    "tests/viewer/test_unusual.py": 30,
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
    names: list[str], number: int, count: int, times: dict[str, int], default: int
) -> list[str]:
    """Give the longest work first to the lightest share, using positive weights."""
    # Extra shares cannot have any files; do not allocate a slot for each one.
    totals = [0] * min(count, len(names))
    chosen = []
    for name in sorted(names, key=lambda n: (-times.get(n, default), n)):
        slot = totals.index(min(totals))
        totals[slot] += times.get(name, default)
        if slot + 1 == number:
            chosen.append(name)
    return sorted(chosen)


def files(search: bool, part: str) -> list[str]:
    """Select whole modules so module fixtures and all parameter values stay together."""
    tests = Path("tests")
    paths = set(tests.rglob("test_*.py")) | set(tests.rglob("*_test.py"))
    selected = [
        str(p) for p in paths if (p.stem in SEARCH or p.is_relative_to(tests / "viewer")) == search
    ]
    chosen = share(selected, part, SECONDS, 6)
    if search:
        return chosen
    # xdist takes ordinary tests in small consecutive batches. Start slow
    # modules before workers run out of other work to overlap with them.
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
    costs = _SearchCosts(selected)
    started = perf_counter()
    status = pytest.main(args, plugins=[costs])
    elapsed = perf_counter() - started
    costs.report()
    # Worker times overlap, so the sum of module times is not the wall time.
    report_cost(elapsed_s=elapsed)
    sys.exit(status)
