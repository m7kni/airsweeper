"""The timing run's rows and sums. The run itself is started by hand."""

from __future__ import annotations

import os
import sys
from contextlib import nullcontext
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

        # The filling skips the foreign key checks, so verify() must notice what they would have.
        pg.execute("SET session_replication_role=replica")
        pg.execute("UPDATE event SET recording_id=recording_id+2 WHERE id=1")
        with pytest.raises(AssertionError, match="1 items lie outside their recording"):
            scale.verify(pg)


def test_the_95th_percentile_is_not_the_slowest_of_20() -> None:
    assert scale.high([float(ms) for ms in range(1, 21)]) == 19
    assert scale.high([7.0]) == 7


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
