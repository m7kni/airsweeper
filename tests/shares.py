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
    # recent full CI runs (all phases, not just the slowest 15). Round to
    # 5s and keep the 6s fallback for short or unmeasured modules.
    "tests/test_harvest_cluster.py": 30,
    "tests/test_harvest_copies.py": 110,
    "tests/test_harvest_evidence.py": 20,
    "tests/test_harvest_move_pg.py": 75,
    "tests/test_harvest_move_repair.py": 35,
    "tests/test_harvest_pass_idle.py": 15,
    "tests/test_harvest_pass_queue.py": 10,
    "tests/test_listen_search.py": 50,
    "tests/viewer/test_alerts.py": 75,
    "tests/viewer/test_analysis.py": 25,
    "tests/viewer/test_app.py": 40,
    "tests/viewer/test_audit_coverage.py": 270,
    "tests/viewer/test_auth_http.py": 15,
    "tests/viewer/test_backup.py": 25,
    "tests/viewer/test_bulk_clips.py": 20,
    "tests/viewer/test_calls.py": 130,
    "tests/viewer/test_clip_parents.py": 10,
    "tests/viewer/test_control_agent.py": 20,
    "tests/viewer/test_coverage_load.py": 50,
    "tests/viewer/test_cut.py": 10,
    "tests/viewer/test_day.py": 30,
    "tests/viewer/test_edit_api.py": 15,
    "tests/viewer/test_edits.py": 45,
    "tests/viewer/test_explained.py": 25,
    "tests/viewer/test_export.py": 205,
    "tests/viewer/test_files.py": 15,
    "tests/viewer/test_follows.py": 45,
    "tests/viewer/test_frame_burst.py": 15,
    "tests/viewer/test_harvest_acceptance.py": 10,
    "tests/viewer/test_harvest_media.py": 20,
    "tests/viewer/test_historical_load.py": 10,
    "tests/viewer/test_identities.py": 40,
    "tests/viewer/test_import_order.py": 40,
    "tests/viewer/test_import_sweep.py": 15,
    "tests/viewer/test_ingest.py": 25,
    "tests/viewer/test_items.py": 30,
    "tests/viewer/test_jobs.py": 50,
    "tests/viewer/test_listening.py": 20,
    "tests/viewer/test_live.py": 30,
    "tests/viewer/test_live_ingest.py": 35,
    "tests/viewer/test_meaning.py": 35,
    "tests/viewer/test_media_catalogue.py": 95,
    "tests/viewer/test_messages.py": 20,
    "tests/viewer/test_migrations.py": 25,
    "tests/viewer/test_notices.py": 15,
    "tests/viewer/test_openapi.py": 20,
    "tests/viewer/test_ordered_search.py": 35,
    "tests/viewer/test_packet_compare.py": 10,
    "tests/viewer/test_packets.py": 10,
    "tests/viewer/test_partial_projections.py": 10,
    "tests/viewer/test_pictures.py": 30,
    "tests/viewer/test_positions.py": 15,
    "tests/viewer/test_protection_tiers.py": 10,
    "tests/viewer/test_protocol_fields.py": 10,
    "tests/viewer/test_rds.py": 15,
    "tests/viewer/test_receptions.py": 10,
    "tests/viewer/test_recordings.py": 25,
    "tests/viewer/test_redecode.py": 35,
    "tests/viewer/test_refresh.py": 110,
    "tests/viewer/test_register_modes.py": 10,
    "tests/viewer/test_reload_references.py": 15,
    "tests/viewer/test_request_telemetry.py": 15,
    "tests/viewer/test_rules.py": 20,
    "tests/viewer/test_scale.py": 85,
    "tests/viewer/test_search.py": 105,
    "tests/viewer/test_search_language_http.py": 35,
    "tests/viewer/test_search_paging.py": 55,
    "tests/viewer/test_search_recording.py": 85,
    "tests/viewer/test_signal.py": 75,
    "tests/viewer/test_sparse_order.py": 10,
    "tests/viewer/test_speaker_profiles.py": 20,
    "tests/viewer/test_speech_status.py": 35,
    "tests/viewer/test_suggestions.py": 10,
    "tests/viewer/test_survey_faults.py": 20,
    "tests/viewer/test_survey_group_display.py": 10,
    "tests/viewer/test_survey_quiet.py": 30,
    "tests/viewer/test_sweep_sources.py": 15,
    "tests/viewer/test_tag_management.py": 15,
    "tests/viewer/test_telemetry_replay.py": 25,
    "tests/viewer/test_trunked.py": 50,
    "tests/viewer/test_trunked_topology.py": 10,
    "tests/viewer/test_tunings.py": 15,
    "tests/viewer/test_undo.py": 10,
    "tests/viewer/test_unknown.py": 20,
    "tests/viewer/test_unknown_shape_backfill.py": 15,
    "tests/viewer/test_unusual.py": 60,
    "tests/viewer/test_work_signals.py": 25,
}


# Shard 1/N of search-integration also runs `just test-rolling` (~40s serial,
# equivalent to ~80 worker-seconds under `pytest -n 2`).
ROLLING_WORKER_SECONDS = 80.0


def share(
    names: list[str],
    part: str,
    times: dict[str, int],
    default: int,
    *,
    first_offset: float = 0.0,
) -> list[str]:
    """Select a test share, rejecting a split that would leave empty shares."""
    if not re.fullmatch(r"[1-9]/[1-9]", part):
        raise ValueError("share must look like 2/4")
    number, count = map(int, part.split("/"))
    if not number <= count <= len(names):
        raise ValueError("each share must have at least one file")
    return balanced_share(names, number, count, times, default, first_offset=first_offset)


def balanced_share(
    names: list[str],
    number: int,
    count: int,
    times: dict[str, int],
    default: int,
    *,
    first_speed: float = 1.0,
    first_offset: float = 0.0,
) -> list[str]:
    """Give the longest work first to the share with the least projected elapsed time."""
    # Extra shares cannot have any files; do not allocate a slot for each one.
    slots = min(count, len(names))
    totals = [0.0] * slots
    counts = [0] * slots
    if first_offset > 0 and slots > 1:
        totals[0] = first_offset
    ordered = sorted(names, key=lambda n: (-times.get(n, default), n))
    chosen = []
    for index, name in enumerate(ordered):
        remaining = len(ordered) - index
        empty = [i for i, assigned in enumerate(counts) if assigned == 0]
        slot = empty[0] if remaining == len(empty) else totals.index(min(totals))
        totals[slot] += times.get(name, default) / (first_speed if slot == 0 else 1)
        counts[slot] += 1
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
    chosen = share(
        selected,
        part,
        SECONDS,
        6,
        first_offset=ROLLING_WORKER_SECONDS if search else 0.0,
    )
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
