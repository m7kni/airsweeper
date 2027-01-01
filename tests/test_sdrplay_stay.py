"""An SDRplay, and both tuners of an RSPduo, run on between the files of a long visit."""

from datetime import datetime
from itertools import pairwise
from pathlib import Path

import numpy as np
import pytest

from airsweeper import config, plan, record
from airsweeper.cli import main
from airsweeper.sigmf import Meta, read_meta
from airsweeper.sources import sdrplay
from tests.test_sdrplay import duo_args, play

__all__ = ["duo_args", "play"]  # fixtures

RATE = 2_000_000


@pytest.fixture
def captures(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Each time that the worker is asked to start the radio."""
    asked: list[str] = []
    request = sdrplay.SDRplay.request

    def noted(self: sdrplay.SDRplay, command: str, **fields: object) -> object:
        if command in ("capture", "pair"):
            asked.append(command)
        return request(self, command, **fields)  # ty: ignore[invalid-argument-type]

    monkeypatch.setattr(sdrplay.SDRplay, "request", noted)
    return asked


def _record(folder: Path, seconds: float) -> int:
    (folder / "config.toml").write_text(f"""[storage]
reserve_gb = 0
[[radio]]
label = "play"
driver = "sdrplay"
soapy_driver = "sdrplay"
allowed_drivers = ["sdrplay"]
rate_hz = {RATE}
gains = {{rfgr = 1, ifgr = 30}}
[[pass]]
name = "long"
ranges_mhz = [[50.0, 50.1]]
seconds = {seconds}
""")
    return main(["record", "--data", str(folder)])


def _saved(folder: Path) -> list[Meta]:
    metas = [read_meta(path) for path in folder.rglob("*.sigmf-meta")]
    assert not [
        path for path in folder.rglob("*") if "pending" in str(path) or ".part" in str(path)
    ]
    return sorted(metas, key=lambda meta: (meta.radio, meta.part))


def _joined(folder: Path, metas: list[Meta]) -> np.ndarray:
    """Every sample holds its own number."""
    return np.concatenate([np.fromfile(next(folder.rglob(m.file)), np.uint32) for m in metas])


def _linked(metas: list[Meta]) -> None:
    assert [meta.follows for meta in metas] == ["", *(meta.name for meta in metas[:-1])]
    for before, after in pairwise(metas):
        step = datetime.fromisoformat(after.start) - datetime.fromisoformat(before.start)
        assert step.total_seconds() == pytest.approx(before.seconds, abs=0.002)


@pytest.fixture
def live(play: tuple[config.Radio, np.ndarray], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OTEL_SDK_DISABLED", "true")
    monkeypatch.setenv("TEST_PLAY_LIVE", "60")
    monkeypatch.setattr(plan, "LONGEST_S", 0.2)


def test_one_tuner_loses_nothing_between_files(
    live: None, captures: list[str], tmp_path: Path
) -> None:
    folder = tmp_path / "data"
    folder.mkdir()
    assert _record(folder, 0.7) == 0
    metas = _saved(folder / "recordings")
    assert [meta.samples for meta in metas] == [RATE // 5] * 3 + [RATE // 10]
    _linked(metas)
    samples = _joined(folder, metas)
    assert np.array_equal(samples, np.arange(samples[0], samples[0] + 7 * RATE // 10))
    assert captures == ["capture"]
    assert all(
        meta.rf_chain and meta.rf_chain["gains"] == {"rfgr": 1, "ifgr": 30} for meta in metas
    )


def test_a_visit_may_have_more_paths_than_a_header_holds(
    live: None, captures: list[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(plan, "LONGEST_S", 0.002)
    folder = tmp_path / ("long" * 50)
    folder.mkdir()
    assert _record(folder, 0.6) == 0
    metas = _saved(folder / "recordings")
    assert len(metas) * len(str(folder)) > sdrplay.MAX_HEADER
    assert captures == ["capture"]
    samples = _joined(folder, metas)
    assert np.array_equal(samples, np.arange(samples[0], samples[0] + 6 * RATE // 10))


def test_both_tuners_lose_nothing_between_files(
    live: None, captures: list[str], duo_args: list[str], tmp_path: Path
) -> None:
    path = tmp_path / "radio.toml"
    path.write_text(path.read_text().replace("seconds = 0.1", "seconds = 0.7"))
    out = tmp_path / "pairs"
    assert main(["record-duo", *duo_args, "--out", str(out), "--pass", "pair"]) == 0
    assert len(list(out.iterdir())) == 4
    metas = _saved(out)
    for channel in (0, 1):
        mine = [meta for meta in metas if meta.radio == f"tuner-{channel}"]
        assert [meta.samples for meta in mine] == [RATE // 5] * 3 + [RATE // 10]
        _linked(mine)
        assert all(meta.dropped in (None, 0) and not meta.gaps for meta in mine)
        samples = _joined(out, mine)
        assert np.array_equal(samples, np.arange(samples[0], samples[0] + 7 * RATE // 10))
        assert [meta.global_index for meta in mine] == [
            samples[0] + RATE // 5 * part for part in range(4)
        ]
    assert captures == ["pair"]
    assert main(["join", *map(str, out.iterdir()), "--out", str(tmp_path / "whole")]) == 0
    assert {read_meta(path).samples for path in (tmp_path / "whole").glob("*.sigmf-meta")} == {
        7 * RATE // 10
    }


@pytest.mark.parametrize("tuners", [1, 2])
def test_finished_files_survive_a_radio_that_fails(
    live: None,
    duo_args: list[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    tuners: int,
) -> None:
    # Two seconds of later samples show that a file is good, so the first two are safe here.
    monkeypatch.setenv("TEST_PLAY_LIVE", "2.7")
    folder = tmp_path / "data"
    folder.mkdir()
    if tuners == 1:
        monkeypatch.setattr("airsweeper.record.TRIES", 1)
        assert _record(folder, 4) != 0
    else:
        path = tmp_path / "radio.toml"
        path.write_text(path.read_text().replace("seconds = 0.1", "seconds = 4"))
        assert main(["record-duo", *duo_args, "--out", str(folder), "--pass", "pair"]) != 0
    metas = _saved(folder)
    assert [meta.part for meta in metas] == [*range(len(metas) // tuners)] * tuners
    assert 2 * tuners <= len(metas) <= 4 * tuners
    for meta in metas:
        samples = _joined(folder, [meta])
        assert np.array_equal(samples, np.arange(samples[0], samples[0] + RATE // 5))


def test_no_room_ends_the_visit_and_the_worker(
    live: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workers = []
    launch = sdrplay.SDRplay._launch

    def noted(self: sdrplay.SDRplay) -> None:
        launch(self)
        workers.append(self.child)

    monkeypatch.setattr(sdrplay.SDRplay, "_launch", noted)
    answers = iter([None, "the disk is full", "the disk is full"])
    monkeypatch.setattr(record, "lacks_room", lambda *_: next(answers, None))
    monkeypatch.setattr(record, "remove_oldest", lambda *_: False)
    folder = tmp_path / "data"
    folder.mkdir()
    assert _record(folder, 0.7) == 0
    metas = _saved(folder / "recordings")
    assert [meta.part for meta in metas] == [0, 1, 2, 3]
    # The second try starts the radio again, so its first file continues nothing.
    assert [meta.follows for meta in metas] == ["", "", metas[1].name, metas[2].name]
    assert all(child is not None and child.poll() is not None for child in workers)
