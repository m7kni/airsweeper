"""Split CI work by elapsed time. New files take part without a change to the workflow."""

from __future__ import annotations

import os
import re
import sys
from pathlib import Path

# These files and the viewer suite run in full with the search extra and a database.
SEARCH = {
    "test_listen_search",
    "test_leases",
    "test_harvest_cluster",
    "test_listen_automatic",
    "test_harvest_move_pg",
    "test_harvest_move_repair",
    "test_harvest_evidence",
    "test_harvest_copies",
}


# Rounded sums of pytest durations for the longest modules. The numbers affect
# scheduling only. Keep modules not listed here in the rotation.
SECONDS = {
    "tests/live/test_tree.py": 180,
    "tests/test_harvest.py": 170,
    "tests/detectors/test_timing.py": 140,
    "tests/live/test_service.py": 120,
    "tests/detectors/test_timing_fast.py": 110,
    "tests/test_quiet.py": 100,
    "tests/test_program.py": 95,
    "tests/detectors/test_gen2.py": 90,
    "tests/test_privacy.py": 75,
    "tests/detectors/test_srd.py": 55,
    "tests/test_harvest_long_packets.py": 55,
    "tests/detectors/test_ofdm.py": 55,
    "tests/detectors/test_interference.py": 50,
}


def share(names: list[str], part: str, times: dict[str, int], default: int) -> list[str]:
    """Put the longest files first, always giving the next to the lightest share."""
    if not re.fullmatch(r"[1-9]/[1-9]", part):
        raise ValueError("share must look like 2/4")
    number, count = map(int, part.split("/"))
    if not number <= count <= len(names):
        raise ValueError("each share must have at least one file")
    totals = [0] * count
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
    return share(selected, part, SECONDS, 6)


if __name__ == "__main__":
    import pytest

    database = os.getenv("TEST_PARADEDB") == "1"
    try:
        selected = files(database, sys.argv[1])
    except ValueError as error:
        sys.exit(str(error))
    print(*selected, sep="\n", flush=True)
    sys.exit(pytest.main(["-q", "-rs", "--durations=15", *sys.argv[2:], *selected]))
