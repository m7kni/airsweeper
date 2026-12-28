"""Pages, late arrivals and identifiers against a disposable database. All rows are invented."""

from __future__ import annotations

import asyncio
import hashlib
import importlib
import threading
import time
from pathlib import Path

import pytest

from airsweeper import listen_search, listen_store
from airsweeper.harvest import leases, replica
from airsweeper.viewer import ids, paging
from airsweeper.viewer.db import Database
from airsweeper.viewer.errors import Problem

pytest_plugins = ["tests.test_listen_search"]


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _prepare(pg) -> None:
    pg.execute(leases.SCHEMA, prepare=False)
    replica.initialise(pg)


def _source(tmp_path: Path, name: str, *times: str) -> Path:
    path = tmp_path / f"{name}.db"
    with listen_store.run(path, {}) as (db, run):
        rows = [
            (
                "messages",
                {
                    "mode": "example",
                    "utc": f"2025-01-01T{t}Z",
                    "frequency_hz": 100000 + i,
                    "sample_offset": 10 + i,
                    "passed": True,
                    "check": "test",
                    "decoded": {"text": f"invented {name} {i}"},
                },
            )
            for i, t in enumerate(times)
        ]
        listen_store.insert(db, run, tmp_path, rows, {"path": name, "uid": _digest(name)})
    return path


def _load(pg, path: Path) -> None:
    listen_search.sync(
        pg, path, owner=_digest("owner " + path.stem), part="events", digest=_digest(path.stem)
    )


def _read(dsn: Path, work):
    async def run():
        db = Database(dsn.read_text())
        await db.open()
        try:
            async with db.read() as conn:
                return await work(conn)
        finally:
            await db.close()

    return asyncio.run(run())


def test_ties_and_late_arrivals(postgres, tmp_path: Path) -> None:
    pg, dsn = postgres
    _prepare(pg)
    _load(pg, _source(tmp_path, "a", "10:00:00", "10:00:00", "09:00:00"))
    _load(pg, _source(tmp_path, "b", "10:00:00", "11:00:00"))
    expected = [
        key for (key,) in pg.execute("SELECT event_key FROM radio.event ORDER BY t DESC,uid DESC")
    ]
    first = _read(dsn, lambda c: paging.page(c, limit=2, columns="e.freq_hz"))
    assert set(first.items[0]) == {"key", "recording", "t", "freq_hz"}
    assert first.items[0]["t"] == "2025-01-01T11:00:00.000000Z"

    _load(pg, _source(tmp_path, "late", "08:00:00", "10:00:00"))
    pages, after = [first], first.after
    while after:
        pages.append(_read(dsn, lambda c, after=after: paging.page(c, after, limit=2)))
        after = pages[-1].after
    assert [item["key"] for page in pages for item in page.items] == expected
    counted = _read(dsn, lambda c: paging.arrivals(c, first.marker))
    assert counted == {"count": 2, "state": "exact"}
    old = _read(
        dsn,
        lambda c: paging.arrivals(
            c, first.marker, where="e.t<%(t)s", params={"t": "2025-01-01T09:00Z"}
        ),
    )
    assert old["count"] == 1


def test_two_loads_at_once(postgres, tmp_path: Path) -> None:
    """The second load must wait, or its higher numbers could be seen before the lower ones."""
    pg, dsn = postgres
    _prepare(pg)
    _load(pg, _source(tmp_path, "base", "12:00:00", "11:00:00"))
    one, two = (_source(tmp_path, name, "10:00:00") for name in ("one", "two"))

    def second() -> None:
        with importlib.import_module("psycopg").connect(dsn.read_text(), autocommit=True) as other:
            other.execute("SET search_path=radio,public")
            _load(other, two)

    loading = threading.Thread(target=second)
    waiting = "SELECT EXISTS(SELECT FROM pg_locks WHERE locktype='advisory' AND NOT granted)"
    with pg.transaction():
        _load(pg, one)
        loading.start()
        end = time.monotonic() + 10
        while not pg.execute(waiting).fetchone()[0]:
            assert time.monotonic() < end, "the second load did not wait"
            time.sleep(0.05)
        first = _read(dsn, lambda c: paging.page(c, limit=1))
    loading.join(20)
    assert pg.execute("SELECT count(*) FROM radio.event").fetchone() == (4,)
    rest = _read(dsn, lambda c: paging.page(c, first.after))
    assert [item["t"][11:13] for item in first.items + rest.items] == ["12", "11"]
    assert _read(dsn, lambda c: paging.arrivals(c, first.marker))["count"] == 2


def test_one_short_key_in_two_recordings(postgres, tmp_path: Path) -> None:
    pg, dsn = postgres
    _prepare(pg)
    for name in ("a", "b"):
        _load(pg, _source(tmp_path, name, "10:00:00"))
    short = "c" * 32
    expected = []
    for number, uid in pg.execute("SELECT id,uid FROM radio.recording ORDER BY uid").fetchall():
        key = short + str(number) * 32
        pg.execute(
            "UPDATE radio.event SET uid=%s,event_key_bytes=decode(%s,'hex') WHERE recording_id=%s",
            (short, key, number),
        )
        expected.append({"key": key, "recording": uid.hex})
    assert _read(dsn, lambda c: ids.find(c, short)) == {"items": expected, "several": True}
    one = {"items": expected[1:], "several": False}
    assert _read(dsn, lambda c: ids.find(c, expected[1]["key"])) == one
    assert _read(dsn, lambda c: ids.find(c, short, expected[1]["recording"])) == one


def test_a_place_is_sealed() -> None:
    text = paging._seal(paging._Place(123456789))
    assert paging._open(text).marker == 123456789
    for bad in ("", "x", "é", text[:-2], ("B" if text[0] == "A" else "A") + text[1:]):
        with pytest.raises(Problem, match="expired"):
            paging._open(bad)
