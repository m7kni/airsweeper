"""A new file must run in exactly one job, even when the runners list files differently."""

import json
import os
import subprocess
import sys
from collections import Counter
from pathlib import Path

import pytest

from tests.shares import files, share


def test_every_file_has_one_job(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    ordinary = ["tests/test_new.py", "tests/detectors/new_test.py"]
    search = ["tests/test_leases.py", "tests/viewer/test_new.py"]
    for name in ordinary + search:
        path = Path(name)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
    for database, expected in ((False, ordinary), (True, search)):
        assert Counter(files(database, "1/2") + files(database, "2/2")) == Counter(expected)


def test_search_costs_include_all_phases_on_failure(tmp_path: Path) -> None:
    folder = tmp_path / "tests/viewer"
    folder.mkdir(parents=True)
    module = folder / "test_example.py"
    module.write_text(
        "import pytest\n"
        '@pytest.mark.parametrize("value", range(6))\n'
        "def test_example(value): assert value != 4\n"
    )
    result = subprocess.run(
        [sys.executable, "-m", "tests.shares", "1/1"],
        cwd=tmp_path,
        env={
            **os.environ,
            "PYTHONPATH": str(Path(__file__).resolve().parents[1]),
            "TEST_PARADEDB": "1",
        },
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert result.returncode == 1 and "1 failed, 5 passed" in result.stdout, result.stderr
    rows = [
        json.loads(line.removeprefix("share-cost-v1 "))
        for line in result.stdout.splitlines()
        if line.startswith("share-cost-v1 ")
    ]
    assert len(rows) == 2
    cost, summary = rows
    assert cost["module"] == "tests/viewer/test_example.py"
    assert cost["phase_n"] == {"setup": 6, "call": 6, "teardown": 6}
    assert cost["total_s"] == pytest.approx(sum(cost["phase_s"].values()))
    assert 0 < cost["total_s"] <= summary["elapsed_s"]
    assert "::" not in str(rows)


def test_search_starts_long_modules_while_both_workers_are_free(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests import shares

    monkeypatch.chdir(tmp_path)
    folder = Path("tests/viewer")
    folder.mkdir(parents=True)
    names = [str(folder / f"test_{letter}.py") for letter in "abcd"]
    for name in names:
        Path(name).touch()
    monkeypatch.setattr(shares, "SECONDS", {names[2]: 30, names[3]: 60})
    # Starting the longest module last leaves one worker idle for most of
    # its duration.
    assert files(True, "1/1") == [names[3], names[2], names[0], names[1]]


def test_loadfile_does_not_replace_the_plan_with_test_count_order(tmp_path: Path) -> None:
    folder = tmp_path / "tests/viewer"
    folder.mkdir(parents=True)
    # Two new modules have equal weight. The first must still run first
    # even though the second contains more tests. One worker removes races.
    (folder / "test_first_new.py").write_text(
        'from pathlib import Path\ndef test_first(): Path("started").touch()\n'
    )
    (folder / "test_second_new.py").write_text(
        'from pathlib import Path\ndef test_second(): assert Path("started").exists()\n'
        'def test_third(): assert Path("started").exists()\n'
    )
    result = subprocess.run(
        [sys.executable, "-m", "tests.shares", "1/1", "-n", "1", "--dist", "loadfile"],
        cwd=tmp_path,
        env={
            **os.environ,
            "PYTHONPATH": str(Path(__file__).resolve().parents[1]),
            "TEST_PARADEDB": "1",
        },
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert result.returncode == 0 and "3 passed" in result.stdout, result.stdout + result.stderr


def test_the_longest_file_gets_room() -> None:
    modules = ["a", "b", "c", "d"]
    times = {"a": 3}
    assert share(modules, "1/2", times, 1) == ["a"]
    assert share(modules[::-1], "2/2", times, 1) == ["b", "c", "d"]


@pytest.mark.parametrize("part", ["0/1", "2/1", "1/2", "missing"])
def test_bad_or_empty_share_fails(part: str) -> None:
    with pytest.raises(ValueError):
        share(["one"], part, {}, 1)


def test_start_expensive_ordinary_modules_while_workers_are_free(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests import shares

    monkeypatch.chdir(tmp_path)
    Path("tests").mkdir()
    for name in ("test_a", "test_b", "test_z"):
        Path(f"tests/{name}.py").touch()
    monkeypatch.setattr(shares, "SECONDS", {"tests/test_z.py": 50, "tests/test_b.py": 15})
    assert files(False, "1/1") == ["tests/test_z.py", "tests/test_b.py", "tests/test_a.py"]


def test_first_offset_reserves_room_without_starving_small_shares() -> None:
    modules = ["a", "b", "c", "d", "e"]
    times = {"a": 100, "b": 90, "c": 80, "d": 70, "e": 60}
    first = share(modules, "1/2", times, 6, first_offset=80)
    second = share(modules, "2/2", times, 6, first_offset=80)
    assert Counter(first + second) == Counter(modules)
    assert sum(times[m] for m in first) < sum(times[m] for m in second)

    # Even when the offset exceeds small modules, no share is left empty.
    tiny = ["x", "y", "z"]
    tiny_times = {"x": 500, "y": 5, "z": 5}
    parts = [share(tiny, f"{i}/3", tiny_times, 5, first_offset=80) for i in (1, 2, 3)]
    assert all(parts)
    assert Counter(item for part in parts for item in part) == Counter(tiny)


def test_search_four_shards_cover_all_modules() -> None:
    parts = [files(True, f"{i}/4") for i in range(1, 5)]
    assert all(parts)
    all_files = [item for part in parts for item in part]
    assert len(all_files) == len(set(all_files))
    assert Counter(all_files) == Counter(files(True, "1/1"))
