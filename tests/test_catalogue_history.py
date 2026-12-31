"""Capture times and sample removal across persistent catalogue connections."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

import numpy as np
import pytest

from airsweeper.catalogue import Catalogue
from airsweeper.config import Config, PassPlan, Radio, Storage
from airsweeper.maintain import bring_in, select
from airsweeper.reclaim import remove_oldest
from airsweeper.record import Recorder
from airsweeper.sigmf import Meta, RecordingError, meta_path, read_meta
from airsweeper.sources.base import Capture, RadioInfo
from airsweeper.storage import GB, Folder, adopt, remove
from airsweeper.synth.scene import mix, write_scene

WHOLE = "2026-01-01T00:00:00Z"
LATER = "2026-01-01T00:00:00.500001Z"
HZ = 40_000_000
RATE = 300_000


def _noise(centre: int, rate: int, seconds: float) -> np.ndarray:
    return mix([], centre, rate, seconds, np.random.default_rng(1))


def _pair(folder: Path, name: str, start: str) -> Meta:
    return write_scene(folder, name, _noise(HZ, 1000, 0.2), HZ, 1000, start=start)


class _Source:
    def describe(self) -> RadioInfo:
        return RadioInfo("synthetic", 24_000_000, 50_000_000, (RATE,), 0.83, (0.0,), "ci16_le")

    def capture(
        self, centre_hz: int, rate_hz: int, seconds: float, gain: float, path: Path
    ) -> Capture:
        iq = _noise(centre_hz, rate_hz, seconds)
        (iq.view(np.float32) * 32768).astype("<i2").tofile(path)
        return Capture(iq.size, 0, datetime(2026, 1, 1, microsecond=250_000, tzinfo=UTC), seconds)

    def close(self) -> None:
        pass


def test_recorded_and_imported_starts_sort_in_utc(tmp_path: Path) -> None:
    folder = Folder(tmp_path / "output")
    folder.make()
    source = tmp_path / "input"
    whole = _pair(source, "whole", WHOLE)
    later = _pair(source, "later", "2025-12-31T23:00:00.500001-01:00")
    config = Config(storage=Storage(reserve_gb=0))
    with closing(Catalogue(folder.catalogue)) as catalogue:
        for meta in (later, whole):
            bring_in(folder, catalogue, meta_path(source, meta.name))
    radio = Radio("fixture", "synthetic", gain=0)
    receiver = _Source()
    Recorder(folder, config, radio, [(radio, receiver.describe())], receiver).run(
        [PassPlan("fixture", ((40.0, 40.01),), seconds=0.1)]
    )
    with closing(Catalogue(folder.catalogue, readonly=True)) as catalogue:
        rows = catalogue.rows("SELECT start FROM recording ORDER BY start")
        assert [r["start"] for r in rows] == [
            "2026-01-01T00:00:00.000000Z",
            "2026-01-01T00:00:00.250000Z",
            LATER,
        ], "capture starts must be stored in UTC order"
        # Before is exclusive and since inclusive, even at a whole second with an offset.
        boundary = "2026-01-01T01:00:00+01:00"
        assert select(catalogue, ("ready",), before=boundary) == []
        assert [r["name"] for r in select(catalogue, ("ready",), since=boundary)][:1] == ["whole"]
    assert read_meta(meta_path(folder.recordings, later.name)).start == later.start


def test_adopting_an_old_catalogue_corrects_start_without_replacing_the_row(tmp_path: Path) -> None:
    folder = Folder(tmp_path)
    folder.make()
    meta = _pair(folder.recordings, "old", WHOLE)
    with closing(Catalogue(folder.catalogue)) as old:
        key = old.add_recording(meta, 800)
        old.db.execute("UPDATE recording SET start = ?, attempts = 2 WHERE id = ?", (WHOLE, key))
        version = old.rows("PRAGMA user_version")[0][0]
    with closing(Catalogue(folder.catalogue, readonly=True)) as reader:
        assert reader.rows("SELECT start FROM recording")[0][0] == WHOLE
    with closing(Catalogue(folder.catalogue)) as new:
        assert adopt(folder, new) == []
        rows = new.rows("SELECT id, start, attempts FROM recording")
        assert [tuple(r) for r in rows] == [(key, "2026-01-01T00:00:00.000000Z", 2)]
        assert new.rows("PRAGMA user_version")[0][0] == version
    assert read_meta(meta_path(folder.recordings, meta.name)).start == WHOLE


def test_readonly_catalogue_escapes_path(tmp_path: Path) -> None:
    path = tmp_path / "sweep ?#%2F.db"
    with closing(Catalogue(path)) as writer:
        writer.radio("fixture", "synthetic")
    with closing(Catalogue(path, readonly=True)) as reader:
        assert reader.rows("SELECT label FROM radio")[0][0] == "fixture"
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            reader.radio("another", "synthetic")
    assert set(tmp_path.glob("*.db")) == {path}


def test_remove_oldest_serialises_unlink_and_byte_accounting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = Folder(tmp_path)
    folder.make()
    old = _pair(folder.recordings, "old", WHOLE)
    new = _pair(folder.recordings, "new", LATER)
    config = Config(storage=Storage(reserve_gb=0, limit_gb=folder.used() / GB, delete_oldest=True))
    query = "SELECT name, state, bytes FROM recording ORDER BY id"
    with (
        closing(Catalogue(folder.catalogue)) as catalogue,
        closing(Catalogue(folder.catalogue)) as other,
    ):
        size = (folder.recordings / old.file).stat().st_size
        for meta in (old, new):
            key = catalogue.add_recording(meta, size)
            catalogue.set_state(key, "done")
        # A catalogue with both an older unpadded start and a new canonical start.
        catalogue.db.execute("UPDATE recording SET start = ? WHERE name = 'old'", (WHOLE,))
        other.db.execute("PRAGMA busy_timeout=0")
        unlink = Path.unlink
        during = []

        def observe_unlink(path: Path, missing_ok: bool = False) -> None:
            if path in (folder.recordings / old.file, folder.recordings / new.file):
                try:
                    with other.transaction():
                        locked = False
                except sqlite3.OperationalError as error:
                    assert error.sqlite_errorcode == sqlite3.SQLITE_BUSY
                    locked = True
                during.append((path.name, locked, [tuple(r) for r in other.rows(query)]))
            unlink(path, missing_ok=missing_ok)

        monkeypatch.setattr(Path, "unlink", observe_unlink)
        assert remove_oldest(folder, config, catalogue) == 1
        assert during == [(old.file, True, [("old", "done", size), ("new", "done", size)])]
        assert [tuple(r) for r in other.rows(query)] == [
            ("old", "removed", 0),
            ("new", "done", size),
        ]
        assert remove_oldest(folder, config, other) == 0
    assert read_meta(meta_path(folder.recordings, old.name)).removed
    assert not (folder.recordings / old.file).exists()
    assert (folder.recordings / new.file).is_file()


def test_removal_retries_failed_unlink_without_losing_byte_count(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = Folder(tmp_path)
    folder.make()
    meta = _pair(folder.recordings, "retry", WHOLE)
    sample = folder.recordings / meta.file
    size = sample.stat().st_size
    with closing(Catalogue(folder.catalogue)) as catalogue:
        key = catalogue.add_recording(meta, size)
        catalogue.set_state(key, "done")

        def denied(path: Path, missing_ok: bool = False) -> None:
            raise PermissionError("unlink denied")

        with monkeypatch.context() as m:
            m.setattr(Path, "unlink", denied)
            with pytest.raises(PermissionError, match="unlink denied"):
                remove(folder, catalogue, key)
        query = "SELECT state, bytes FROM recording"
        assert tuple(catalogue.rows(query)[0]) == ("done", size)
        assert sample.exists()
        assert remove(folder, catalogue, key) == size
        assert tuple(catalogue.rows(query)[0]) == ("removed", 0)
        assert remove(folder, catalogue, key) == 0
        assert not sample.exists()


def test_import_move_rejects_bad_start_without_moving_samples(tmp_path: Path) -> None:
    source = tmp_path / "source"
    meta = _pair(source, "bad", "not a time")
    sidecar = meta_path(source, meta.name)
    folder = Folder(tmp_path / "output")
    folder.make()
    with closing(Catalogue(folder.catalogue)) as catalogue:
        with pytest.raises(RecordingError, match="invalid capture start"):
            bring_in(folder, catalogue, sidecar, move=True)
        assert catalogue.rows("SELECT id FROM recording") == []
    assert sidecar.is_file()
    assert (source / meta.file).is_file()
    assert list(folder.recordings.iterdir()) == []
