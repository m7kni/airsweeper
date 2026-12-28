"""A new file must run in exactly one job, even when the runners list files differently."""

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
