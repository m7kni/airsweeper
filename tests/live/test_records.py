"""How a recording is put away. The samples are zeros."""

from __future__ import annotations

from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from airsweeper.catalogue import Catalogue
from airsweeper.config import Config, Radio, Storage
from airsweeper.live import records
from airsweeper.live.records import Recording, Records
from airsweeper.sigmf import read_meta
from airsweeper.sources.base import RadioInfo
from airsweeper.storage import Folder, adopt

RATE = 1000
FACTS: dict[str, Any] = {
    "hz": 100_000_100, "mode": "nfm", "centre_hz": 100_000_000, "rate_hz": RATE, "usable_hz": 800,
    "gain": 1.0, "format": "ci16_le",
}  # fmt: skip


def begun(root: Path, seconds: float, samples: int) -> tuple[Records, Recording]:
    store = Records(Folder(root), Config(storage=Storage(reserve_gb=0)))
    one = store.begin("a", "synthetic", FACTS, seconds)
    part = one.part_samples
    for number in range(-(-samples // part)):
        size = 4 * min(part, samples - number * part)
        (store.folder.recordings / f"{one.id}.{number}.live").write_bytes(bytes(size))
    one.began = "2026-01-01T00:00:00+00:00"
    return store, one


def test_a_long_recording_has_one_identifier_in_every_part(tmp_path: Path) -> None:
    store, one = begun(tmp_path, 130, 130 * RATE)
    one.dropped, one.gaps = 700, [[10_000, 200], [70_000, 500]]
    store.finish(one)
    assert (one.state, one.recorded_s) == ("complete", 130.0)
    assert one.parts == [one.id, f"{one.id}-2", f"{one.id}-3"]
    metas = [read_meta(tmp_path / "recordings" / f"{name}.sigmf-meta") for name in one.parts]
    assert {meta.pass_name for meta in metas} == {one.id}
    assert [meta.part for meta in metas] == [0, 1, 2]
    assert [meta.samples for meta in metas] == [60_000, 60_000, 10_000]
    assert [meta.gaps for meta in metas] == [((10_000, 200),), ((10_000, 500),), ()]
    assert [meta.dropped for meta in metas] == [200, 500, 0]
    # lost samples still took time
    assert [meta.start for meta in metas] == [
        "2026-01-01T00:00:00.000Z", "2026-01-01T00:01:00.200Z", "2026-01-01T00:02:00.700Z"
    ]  # fmt: skip
    assert [part["state"] for part in store.processing(one)] == ["ready"] * 3


@pytest.mark.parametrize("step", ["sync_folder", "write_meta", "Catalogue", "save"])
def test_putting_away_can_be_cut_off_anywhere(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    store, one = begun(tmp_path, 100, 90 * RATE)

    def broken(*_: object, **__: object) -> None:
        raise OSError(28, "No space left on device")

    with monkeypatch.context() as patch:
        patch.setattr(Records if step == "save" else records, step, broken)
        with pytest.raises(OSError, match="No space"):
            store.finish(one)
        assert one.state == "saving", "it must not look finished"
        if step == "Catalogue":
            assert records.shown(one)["recorded_s"] == 90, "not the 100 seconds requested"
    again = Records(store.folder, store.config)
    [left] = again.unfinished()
    assert left.id == one.id
    again.finish(left)
    assert (left.state, left.recorded_s) == ("partial", 90.0)
    with closing(Catalogue(store.folder.catalogue)) as catalogue:
        assert catalogue.count("ready", "a-live") == 2
        # The analysis may take it before a second attempt, which must not start it again.
        catalogue.db.execute("UPDATE recording SET state = 'preparing'")
        again.finish(left)
        assert catalogue.count("preparing") == 2
        assert adopt(store.folder, catalogue) == []
    assert not list(store.folder.recordings.glob("*.live"))


def test_a_damaged_state_file_keeps_the_samples(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    store, one = begun(tmp_path, 10, 5 * RATE)
    (tmp_path / "live" / f"{one.id}.json").write_text("{")
    again = Records(store.folder, store.config)
    assert "is damaged" in capsys.readouterr().out
    assert [path.name for path in again.left_behind()] == [f"{one.id}.0.live"]


def test_a_state_file_cannot_name_another_place(tmp_path: Path) -> None:
    store, one = begun(tmp_path, 10, 5 * RATE)
    path = tmp_path / "live" / f"{one.id}.json"
    path.write_text(path.read_text().replace(one.id, "../elsewhere"))
    assert Records(store.folder, store.config).known == {}


@pytest.mark.parametrize("seconds", [0, 100])
def test_room_is_kept_for_every_radio_of_a_plan(tmp_path: Path, seconds: int) -> None:
    radios = (
        Radio("a", "synthetic"),
        Radio("b", "synthetic"),
        Radio("c", "synthetic", rate_hz=500),
    )
    store = Records(Folder(tmp_path), Config(radios=radios))
    # as the radios list them: best first, and samples of 4, 8 and 2 bytes
    for label, rates, format_ in (
        ("a", (10_000, RATE), "ci16_le"),
        ("b", (3_000, 2_000), "cf32_le"),
        ("c", (9_000,), "cu8"),
    ):
        store.infos[label] = RadioInfo("synthetic", 1, 2, rates, 0.8, (0.0,), format_)
    plan = 4 * 60 * (10_000 * 4 + 3_000 * 8 + 500 * 2)
    live = seconds * RATE * 4

    def lacks(limit: int) -> str | None:
        storage = Storage(reserve_gb=0, limit_gb=limit / 1e9)
        store.config = Config(storage=storage, radios=radios)
        return store.lacks_room(FACTS, seconds)

    assert lacks(plan + live + 1000) is None
    assert lacks(plan + live - 1000)
    del store.infos["b"]  # not opened yet, so it may be the largest of its kind
    assert lacks(plan + live + 1000)
