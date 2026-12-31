"""The timing run's rows and sums. The run itself is started by hand."""

from __future__ import annotations

import asyncio
import os
import sys
from contextlib import nullcontext
from pathlib import Path
from threading import Event
from unittest.mock import AsyncMock, MagicMock

import pytest

from tests.viewer.data import servers
from tools.viewer import scale


@pytest.mark.skipif(os.getenv("TEST_PARADEDB") != "1", reason="set TEST_PARADEDB=1 with Docker")
def test_the_last_rows_of_a_full_run_have_a_recording() -> None:
    rows = 70_000_000
    with servers.paradedb() as (_, dsn), servers.connect(dsn) as pg:
        scale.prepare(pg)
        scale.fill(dsn, rows, 1)
        scale.fill(dsn, rows, rows - 1999)
        first, last, count = pg.execute(
            "SELECT min(t)-'2025-01-01Z',max(t)-'2025-01-01Z',count(*) FROM event"
        ).fetchall()[0]
        assert count == scale.CHUNK + 2000
        assert first.total_seconds() == 0
        assert 0 < scale.DAYS * 86400 - last.total_seconds() < 0.1
        scale.verify(pg)

        # A real recording can still be the wrong hour. Exercise the event router
        # as well as the verifier, without disabling the view's write trigger.
        pg.execute("UPDATE event SET recording_id=recording_id+2 WHERE id=1")
        with pytest.raises(AssertionError, match="1 items lie outside their recording"):
            scale.verify(pg)


def test_the_95th_percentile_is_not_the_slowest_of_20() -> None:
    assert scale.high([float(ms) for ms in range(1, 21)]) == 19
    assert scale.high([7.0]) == 7


@pytest.mark.parametrize("initial", [False, True])
def test_deferred_summary_failure_stops_scale(
    initial: bool, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A fresh stamp can clear a deferred failure before the final check sees it."""
    pg = MagicMock()
    sizes = MagicMock()
    sizes.fetchone.return_value = (1, "1 kB")
    result = MagicMock()
    pg.execute.side_effect = lambda sql, *args: sizes if isinstance(sql, bytes) else result
    monkeypatch.setattr(servers, "connect", lambda _: nullcontext(pg))
    db = MagicMock(open=AsyncMock(), close=AsyncMock())
    monkeypatch.setattr(scale, "Database", lambda *_: db)
    monkeypatch.setattr(scale.screens, "Database", lambda *_: db)
    stop = Event()
    refreshes = 0

    async def refresh(*args: object) -> bool:
        nonlocal refreshes
        refreshes += 1
        if refreshes == 1:
            result.fetchone.return_value = ("example-step",)
        else:
            result.fetchone.return_value = None
            stop.set()
        return True

    monkeypatch.setattr(scale.refresh, "refresh", refresh)
    with pytest.raises(AssertionError, match="screen summaries failed"):
        if initial:
            monkeypatch.setattr(scale.search_items, "transcripts", AsyncMock())
            asyncio.run(scale.summarise("", mixed=True))
        else:
            load = scale.screens.Load(tmp_path)
            sync = MagicMock(return_value=(1024, 1024, 0))
            monkeypatch.setattr(scale.screens.listen_search, "sync", sync)
            result.fetchall.return_value = [(1024,)]
            asyncio.run(load._work("", Event(), stop))
    assert refreshes == 1


@pytest.mark.parametrize("refresh_start", [4.0, 1.5])
def test_scale_requires_both_warm_phases(
    refresh_start: float, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """All GETs overlap work, but either no GET sees refresh or only the cold GET sees import."""
    load = scale.screens.Load(tmp_path)

    async def work(dsn: str, started: Event, stop: Event):
        started.set()
        stop.wait(5)
        return [(0.0, refresh_start)], [(refresh_start, 5.0)]

    monkeypatch.setattr(load, "_work", work)
    with (
        pytest.raises(AssertionError, match="missing load overlap"),
        load.during("", "map", repeat=2) as gets,
    ):
        gets.extend([(0.5, 1.0), (2.0, 2.5), (3.0, 3.5)])


@pytest.mark.parametrize("name", ["overview", "frames", "timeline"])
def test_pending_hourly_summary(name: str) -> None:
    """Only the unrelated pager recording is waiting. All control frames must remain."""
    viewer = MagicMock()
    result = {
        "count_state": "at least",
        "after": None,
        "pending": 1,
        "events": 100 if name == "frames" else 103,
    }
    if name == "overview":
        result.update(
            frames=100, **{key: {"rows": [{}]} for key in ("channels", "groups", "handsets")}
        )
    elif name == "frames":
        result.update(breakdown=[{"label": "control-1", "events": 100}])
    else:
        result.update(
            breakdown=[{"label": "control", "events": 100}, {"label": "call", "events": 3}]
        )
    reply = viewer.get.return_value
    reply.json.return_value = result
    scale.screens.read(viewer, name, "", 100, [])
    with pytest.raises(AssertionError):
        scale.screens.read(viewer, name, "", 100)
    # The response can agree with itself yet disagree with the database.
    with pytest.raises(AssertionError):
        scale.screens.read(viewer, name, "", 101, [])
    for change in ({"pending": 0}, {"pending": 2}, {"count_state": "exact"}, {"events": 99}):
        reply.json.return_value = result | change
        with pytest.raises(AssertionError):
            scale.screens.read(viewer, name, "", 100, [])
    reply.json.return_value = result | (
        {"groups": {"rows": []}} if name == "overview" else {"breakdown": []}
    )
    with pytest.raises(AssertionError):
        scale.screens.read(viewer, name, "", 100, [])


def test_bounded_summary_requires_a_cursor() -> None:
    viewer = MagicMock()
    result = {
        "count_state": "at least",
        "after": "next",
        "events": 10,
        "breakdown": [{"label": "control-1", "events": 10}],
    }
    reply = viewer.get.return_value
    reply.json.return_value = result
    scale.screens.read(viewer, "frames", "", 100, [])
    for change in ({"after": None}, {"pending": 1}, {"count_state": "exact"}):
        reply.json.return_value = result | change
        with pytest.raises(AssertionError):
            scale.screens.read(viewer, "frames", "", 100, [])


def test_timeline_first_rows_include_continuation_time(monkeypatch: pytest.MonkeyPatch) -> None:
    viewer = MagicMock()
    empty = {"items": [], "after": "next", "marker": "held", "searched_back_to": "earlier"}
    viewer.get.return_value.json.side_effect = [empty, {"items": [1], "marker": "held"}]
    ticks = iter([0.0, 0.6, 0.7, 1.5])
    monkeypatch.setattr(scale.screens, "time", MagicMock(perf_counter=lambda: next(ticks)))
    gets = []
    assert scale.screens.read(viewer, "timeline-list", "", 100, gets) == 1500
    assert gets == [(0.0, 0.6), (0.7, 1.5)]
    assert "view=timeline" in viewer.get.call_args.args[0]
    assert "after=next" in viewer.get.call_args.args[0]
    assert "marker=held" in viewer.get.call_args.args[0]


@pytest.mark.parametrize(("name", "field"), [("map", "points"), ("messages", "items")])
def test_sparse_page_first_rows(name: str, field: str, monkeypatch: pytest.MonkeyPatch) -> None:
    viewer = MagicMock()
    reply = viewer.get.return_value
    empty = {
        field: [],
        "complete": False,
        "after": "next",
        "marker": "held",
        "searched_back_to": "t",
    }
    reply.json.side_effect = [empty, {field: [{"text": "example"}], "marker": "held"}]
    ticks = iter([0.0, 0.7, 0.8, 1.6])
    monkeypatch.setattr(scale.screens, "time", MagicMock(perf_counter=lambda: next(ticks)))
    assert scale.screens.read(viewer, name, "", 100) == 1600
    assert viewer.get.call_args.args[0].endswith("?after=next")


def test_timeline_requires_progress_and_keeps_the_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    viewer = MagicMock()
    empty = {"items": [], "after": "next", "marker": "held", "searched_back_to": "earlier"}
    reply = viewer.get.return_value
    for key in ("after", "marker", "searched_back_to"):
        reply.json.return_value = empty | {key: None}
        with pytest.raises(AssertionError, match="empty without cursor"):
            scale.screens.read(viewer, "timeline-list", "", 100)
    reply.json.return_value = empty
    with pytest.raises(AssertionError, match="repeated cursor"):
        scale.screens.read(viewer, "timeline-list", "", 100)
    reply.json.side_effect = [empty, {"items": [1], "marker": "different"}]
    with pytest.raises(AssertionError, match="changed marker"):
        scale.screens.read(viewer, "timeline-list", "", 100)
    ticks = iter([0.0, 6.0, 6.1, 10.1])
    monkeypatch.setattr(scale.screens, "time", MagicMock(perf_counter=lambda: next(ticks)))
    reply.json.side_effect = [empty, {"items": [1], "marker": "held"}]
    assert scale.screens.read(viewer, "timeline-list", "", 100) == float("inf")


def test_screen_miss_does_not_hide_later_pages(monkeypatch: pytest.MonkeyPatch) -> None:
    pg = MagicMock()
    pg.execute.return_value.fetchall.return_value = [(MagicMock(),)]
    monkeypatch.setattr(servers, "connect", lambda _: nullcontext(pg))
    monkeypatch.setattr(scale, "cool", MagicMock())
    client = MagicMock()
    monkeypatch.setattr(scale.screens, "client", lambda _: nullcontext(client))
    client.get.return_value.json.side_effect = [{"items": []}, {"points": [1]}, {"points": [1]}]
    assert scale.measure_screens("", "", ["timeline-list", "map"], 1, 100) == ["timeline-list"]
    assert client.get.call_args.args[0].endswith("/positions")


@pytest.mark.parametrize("overlap", [True, False], ids=["covered", "gap"])
def test_concurrent_screen_continuations(
    overlap: bool, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """One warm reading can follow a cursor, but every GET still needs load."""
    pg = MagicMock()
    pg.execute.return_value.fetchall.return_value = [(MagicMock(),)]
    monkeypatch.setattr(servers, "paradedb", lambda *args, **kwargs: nullcontext(("example", "")))
    monkeypatch.setattr(servers, "connect", lambda _: nullcontext(pg))
    monkeypatch.setattr(scale.migrate, "apply", MagicMock())
    monkeypatch.setattr(scale, "build", MagicMock(return_value=20000))
    monkeypatch.setattr(scale, "summarise", AsyncMock())
    monkeypatch.setattr(scale, "cool", MagicMock())

    async def work(self: scale.screens.Load, dsn: str, started: Event, stop: Event):
        self._signal("refresh")
        started.set()
        stop.wait(5)
        return [(0.9, 1.5)], [(1.9, 2.5 if overlap else 2.15)]

    monkeypatch.setattr(scale.screens.Load, "_work", work)
    viewer = MagicMock()
    monkeypatch.setattr(scale.screens, "client", lambda _: nullcontext(viewer))
    full = {"items": ["example-item"], "marker": "held"}
    empty = {"items": [], "after": "next", "marker": "held", "searched_back_to": "earlier"}
    viewer.get.return_value.json.side_effect = [full, empty, full, full, full]
    ticks = iter([1.0, 1.1, 2.0, 2.1, 2.2, 2.3, 3.0, 3.1, 4.0, 4.1])
    clock = MagicMock(perf_counter=lambda: next(ticks), monotonic=scale.time.monotonic)
    monkeypatch.setattr(scale.screens, "time", clock)
    monkeypatch.setattr(
        sys, "argv", ["scale", "--screens", "--concurrent", "--repeat", "1", "timeline-list"]
    )

    if overlap:
        scale.main()
        assert "0 of 1 queries missed during load" in capsys.readouterr().out
    else:
        with pytest.raises(SystemExit) as stopped:
            scale.main()
        assert stopped.value.code == 1
        assert "missing load overlap" in capsys.readouterr().out


def test_screen_defaults_exclude_missing_routes(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Discover actual routes, with two deliberately unavailable future pages and no database."""
    monkeypatch.setattr(
        scale.screens,
        "PAGES",
        {
            "overview": ("/trunked/summary?view=overview", "frames"),
            "future-a": ("/example-a", "items"),
            "future-b": ("/example-b", "items"),
        },
    )
    monkeypatch.setattr(servers, "paradedb", lambda *args, **kwargs: nullcontext(("example", "")))
    monkeypatch.setattr(servers, "connect", MagicMock())
    monkeypatch.setattr(scale.migrate, "apply", MagicMock())
    monkeypatch.setattr(scale, "build", MagicMock(return_value=20000))
    monkeypatch.setattr(scale, "summarise", AsyncMock())
    measure = MagicMock(return_value=[])
    monkeypatch.setattr(scale, "measure_screens", measure)
    monkeypatch.setattr(sys, "argv", ["scale", "--screens"])
    scale.main()
    output = capsys.readouterr().out
    assert "future-a" in output and "future-b" in output and "0 of 1 queries" in output
    assert measure.call_args.args[2] == ["overview"]

    monkeypatch.setattr(sys, "argv", ["scale", "--screens", "overview", "future-b"])
    with pytest.raises(SystemExit) as stopped:
        scale.main()
    assert stopped.value.code == 2
    assert "future-b" in capsys.readouterr().err
    assert measure.call_count == 1
