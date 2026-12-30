"""The invented evening holds what the viewer's checks rely on."""

from __future__ import annotations

import errno
import os
import socket
import sqlite3
import subprocess
import tomllib
from collections import Counter
from contextlib import closing
from datetime import timedelta
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import pytest

from tests.viewer import data
from tests.viewer.data import servers


def _stored(folder: Path) -> list[tuple]:
    folder.mkdir(mode=0o700)
    rows = []
    for path in data.stores(folder):
        with closing(sqlite3.connect(path)) as db:
            for table in ("messages", "calls", "observations"):
                rows += db.execute(f"SELECT event_key,utc,fields FROM {table} ORDER BY event_key")
    return rows


def test_the_same_rows_every_time(tmp_path: Path) -> None:
    first = _stored(tmp_path / "a")
    assert len(first) == len({key for key, *_ in first})
    assert first == _stored(tmp_path / "b")


def test_viewer_failure_includes_log(tmp_path: Path) -> None:
    dsn = "host=127.0.0.1 port=1 user=example dbname=example"
    with (
        pytest.raises(RuntimeError, match="did not become ready") as caught,
        servers.viewer(tmp_path, dsn, "unknown_setting = 1\n"),
    ):
        pass
    notes = "\n".join(getattr(caught.value, "__notes__", ()))
    assert "unknown_setting" in notes


def test_viewer_reserves_port_until_startup(
    evening: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    launch = subprocess.Popen
    contested = []

    def compete(*args, **kwargs):
        port = tomllib.loads((tmp_path / "viewer.toml").read_text())["viewer"]["port"]
        contested.append(port)
        try:
            rival.bind(("127.0.0.1", port))
        except OSError as error:
            if error.errno != errno.EADDRINUSE:
                raise
        return launch(*args, **kwargs)

    # Take the selected port just before launch if the viewer has left a gap.
    with socket.socket() as rival:
        monkeypatch.setattr(subprocess, "Popen", compete)
        with servers.viewer(tmp_path, evening) as url:
            assert contested == [urlsplit(url).port]
            assert rival.getsockname()[1] == 0


def _count(pg, sql: str) -> int:
    return pg.execute(f"SELECT count(*) FROM radio.event e WHERE {sql}").fetchone()[0]


def _with(value: str, scheme: str) -> str:
    return f"""EXISTS(SELECT FROM radio.event_party x JOIN radio.party p ON p.id=x.party_id
        WHERE x.event_id=e.id AND p.value='{value}' AND p.scheme='{scheme}')"""


def test_fixed_cases(evening: str) -> None:
    pager = "protocol_id=(SELECT id FROM radio.protocol WHERE name='pocsag') AND kind='message'"
    unknown = """EXISTS(SELECT FROM radio.signal_shape s JOIN radio.signal_group g ON g.id=s.group_id
        WHERE s.event_id=e.id AND g.label='EX-U9')"""
    radio, group = _with("EX-101", "dmr-radio"), _with("EX-TG7", "dmr-group")
    with servers.connect(evening) as pg:
        assert {
            "pager messages": _count(pg, pager),
            "pager messages that failed": _count(pg, pager + " AND checked='failed'"),
            "EX-101 ordinary items": _count(pg, radio + " AND kind<>'frame'"),
            "EX-101 routine items": _count(pg, radio + " AND kind='frame'"),
            "EX-U9 unknown signals": _count(pg, unknown),
            "EX-TG7 frames": _count(pg, group + " AND kind='frame'"),
            "EX-TG7 calls": _count(pg, group + " AND kind='call'"),
        } == data.EXPECTED


def test_awkward_cases(evening: str) -> None:
    with servers.connect(evening) as pg:
        states = {(k, c) for k, c in pg.execute("SELECT DISTINCT kind,checked FROM radio.event")}
        checks = ("passed", "failed", "none")
        assert states == {(k, c) for k in ("frame", "message") for c in checks} | {
            ("call", "none"),  # the store has no check for these two
            ("signal", "none"),
        }
        assert _count(pg, "kind='call' AND encrypted AND seconds IS NOT NULL")
        for kind in ("call", "signal"):
            assert _count(pg, f"kind='{kind}' AND seconds IS NULL")
            assert _count(pg, f"kind='{kind}' AND seconds IS NOT NULL")
        assert _count(pg, "kind='frame' AND checked='passed' AND raw IS NULL")
        assert _count(pg, "raw IS NOT NULL")

        times = Counter(t for (t,) in pg.execute("SELECT t FROM radio.event"))
        assert max(times.values()) >= 6
        spans = pg.execute(
            "SELECT id,radio,start,start+seconds*interval '1 second' FROM radio.recording"
        ).fetchall()
        assert len({receiver for _, receiver, *_ in spans}) == 2
        assert any(a[1] != b[1] and a[2] < b[2] < a[3] for a in spans for b in spans)
        outside = """NOT EXISTS(SELECT FROM radio.recording r WHERE r.id=e.recording_id
            AND e.t>=r.start AND e.t<r.start+r.seconds*interval '1 second')"""
        assert not _count(pg, outside)
        copies = pg.execute("""SELECT count(DISTINCT e.recording_id) FROM radio.document d
            JOIN radio.event e ON e.id=d.event_id WHERE d.text='Heard twice 0'""").fetchone()
        assert copies == (2,)

        hour = timedelta(hours=1)
        empty = (data.EMPTY_HOUR, data.EMPTY_HOUR + hour)
        assert not any(empty[0] <= t < empty[1] for t in times)
        assert not any(a[2] < empty[1] and a[3] > empty[0] for a in spans)
        assert min(times) < empty[0] < max(times)
        london = ZoneInfo("Europe/London")
        before, after = ({t for t in times if s <= t < s + hour} for s in _around_the_change())
        assert {t.astimezone(london).hour for t in before | after} == {1}
        assert before
        assert after


def _around_the_change():
    return data.CLOCK_CHANGE - timedelta(hours=1), data.CLOCK_CHANGE


@pytest.mark.skipif(os.getenv("TEST_PARADEDB") != "1", reason="set TEST_PARADEDB=1 with Docker")
def test_late_import(tmp_path: Path) -> None:
    tmp_path.chmod(0o700)
    newest = "SELECT max(id),max(t) FROM radio.event"
    with servers.paradedb() as (_, dsn), servers.connect(dsn) as pg:
        data.fill(pg, tmp_path, late=False)
        [(marker, last)] = pg.execute(newest).fetchall()
        data.fill(pg, tmp_path, late=True)
        came = pg.execute("SELECT t FROM radio.event WHERE id>%s", (marker,)).fetchall()
        assert len(came) == 7
        assert all(t < last for (t,) in came)
