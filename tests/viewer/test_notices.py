"""Committed search rows wake the worker and reach a streaming HTTP reader."""

import asyncio
import json
from typing import Any

import httpx
import pytest

from airsweeper.viewer import refresh, worker
from airsweeper.viewer.app import create_app
from airsweeper.viewer.db import Database
from tests.viewer.data import servers
from tests.viewer.test_edits import World, world
from tests.viewer.test_refresh import catch_up, evening_in, on

pytest_plugins = ["tests.test_listen_search"]
__all__ = ["evening_in", "world"]


@pytest.mark.parametrize(
    "schema,name",
    [("radio", "0088_dirty-recordings"), ("viewer_derived", "0089_conversation-progress")],
)
def test_missing_refresh_mark(world: World, schema: str, name: str) -> None:
    client = world.browser()
    assert client.get("/readyz").status_code == 200
    assert world.pg.execute(f"DELETE FROM {schema}.migration WHERE name=%s", (name,)).rowcount == 1
    reply = client.get("/readyz")
    assert reply.status_code == 503
    assert reply.json()["error"]["code"] == "wrong_schema"


def test_initial_search_stays_current(
    world: World, evening_in: list, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A worker starting after a full refresh must not undo it before the first search."""
    catch_up(world)
    client = world.browser()

    def indexing() -> bool:
        reply = client.get("/api/v1/search", params={"q": "type:pocsag check:failed"})
        assert reply.status_code == 200
        result = reply.json()
        assert result["items"]
        return result["indexing"]

    # Read in the gap after the worker commits invalidations but before it rebuilds rows.
    rebuild = refresh.refresh

    async def no_time(db: Database) -> bool:
        return await rebuild(db, 0)

    assert not indexing()
    with monkeypatch.context() as patch:
        patch.setattr(refresh, "refresh", no_time)
        on(world, refresh._drain)
        assert not indexing()
        assert world.pg.execute("UPDATE radio.call SET audio_seconds=1").rowcount
        on(world, refresh._drain)
        assert indexing()
    catch_up(world)
    assert not indexing()


def test_revision_during_day_publication(world: World) -> None:
    """A committed regroup must survive the publisher clearing an older request."""
    pg = world.pg
    pg.execute("INSERT INTO viewer_derived.day_page(day) VALUES (current_date)")

    async def run(db: Database) -> None:
        async with asyncio.timeout(10):
            async with db.edit() as publisher:
                # The final membership check has passed, but the page is not committed.
                await publisher.execute("UPDATE viewer_derived.day_page SET due=NULL")
                pg.execute("INSERT INTO radio.dirty_day VALUES (current_date,gen_random_uuid())")
                drain = asyncio.create_task(refresh._drain(db))
                waiting = "SELECT FROM pg_locks WHERE NOT granted AND %s=ANY(pg_blocking_pids(pid))"
                pid = publisher.info.backend_pid
                while not drain.done() and pg.execute(waiting, (pid,)).fetchone() is None:
                    await asyncio.sleep(0.01)
            await drain

    on(world, run)
    assert pg.execute("""SELECT p.due IS NOT NULL FROM viewer_derived.day_page p
        JOIN radio.dirty_day d USING(day) JOIN viewer_derived.day_seen_revision s USING(day,revision)
        WHERE p.day=current_date""").fetchone() == (True,), "lost day revision"


def test_interrupted_refresh_wakes_idle_worker(world: World) -> None:
    async def run(db: Database) -> None:
        await refresh._drain(db)
        await refresh._drain(db)
        world.load("more", ("paper lantern", 1))
        other = Database(world.settings.read_dsn, world.settings.edit_dsn)
        await other.open()
        try:
            assert not await refresh.refresh(other, 0)
        finally:
            await other.close()
        await refresh._drain(db)

    on(world, run)
    reply = world.browser().get("/api/v1/search", params={"q": "lantern"})
    assert reply.status_code == 200
    assert reply.json()["items"]


def test_idle_firefox_stream(world: World) -> None:
    """Firefox checks for traffic for five seconds after a network link changes."""
    folder = world.folder / "idle"
    folder.mkdir()
    headers = {"User-Agent": "Mozilla/5.0 Gecko/20100101 Firefox/162.0"}
    with (
        servers.viewer(folder, world.settings.read_dsn) as url,
        httpx.stream("GET", url + "api/v1/events", headers=headers, timeout=5) as reply,
    ):
        reply.raise_for_status()
        lines = reply.iter_lines()
        assert next(lines) == "event: ready"
        assert next(lines).startswith("data:")
        assert next(lines) == ""
        assert next(lines).startswith(":")  # Keep the connection alive without a change hint.


def test_transcript_notice(world: World, evening_in: list, monkeypatch: pytest.MonkeyPatch) -> None:
    catch_up(world)
    monkeypatch.setattr(refresh, "_running", {})
    [(call,)] = world.pg.execute(
        "SELECT id FROM radio.event WHERE kind='call' AND NOT encrypted ORDER BY id LIMIT 1"
    ).fetchall()
    insert = """INSERT INTO radio.document(event_id,part,t,freq_hz,text,text_hash)
        SELECT id,'transcript',t,freq_hz,'paper lantern',md5('lantern')::uuid
        FROM radio.event WHERE id=%s"""
    pg = world.pg
    with pg.transaction(force_rollback=True):
        pg.execute(insert, (call,))
    assert not pg.execute("SELECT FROM radio.dirty_recording WHERE words IS NOT NULL").fetchall()

    async def run(db: Database) -> None:
        app: Any = create_app(world.settings)
        scope = {
            "type": "http",
            "method": "GET",
            "path": "/api/v1/events",
            "query_string": b"",
            "headers": [(b"host", b"localhost")],
            "client": ("127.0.0.1", 1),
        }
        output: asyncio.Queue[bytes] = asyncio.Queue()
        closed = asyncio.Event()

        async def receive() -> dict:
            await closed.wait()
            return {"type": "http.disconnect"}

        async def send(message: dict) -> None:
            if message["type"] == "http.response.start":
                assert message["status"] == 200
                assert dict(message["headers"])[b"content-type"].startswith(b"text/event-stream")
            elif body := message.get("body"):
                output.put_nowait(body)

        lanes = worker._Lanes(world.settings)
        async with app.app.router.lifespan_context(app.app), asyncio.TaskGroup() as tasks:
            tasks.create_task(app(scope, receive, send))
            tasks.create_task(lanes.listen(db))  # no periodic worker to mask a missed notice
            try:
                async with asyncio.timeout(10):
                    assert await output.get() == b'event: ready\ndata: {"unread":0}\n\n'
                    while "recordings" not in refresh._running:
                        await asyncio.sleep(0.01)
                    await refresh._running["recordings"]
                async with asyncio.timeout(2):
                    pg.execute(insert, (call,))
                    while True:
                        if (await output.get()).startswith(b"event: arrival") and pg.execute(
                            "SELECT transcript FROM viewer_derived.search_item WHERE event=%s",
                            (call,),
                        ).fetchone() == ("paper lantern",):
                            break
                assert not pg.execute(
                    "SELECT FROM viewer_derived.loaded WHERE stamp IS NULL OR failed IS NOT NULL"
                ).fetchall()
                async with asyncio.timeout(2):
                    (key,) = pg.execute("""INSERT INTO viewer.job(kind,spec,state,progress,total)
                        VALUES('example','{}','running',2,3) RETURNING id""").fetchone()
                    while not (frame := await output.get()).startswith(b"event: job"):
                        pass
                    assert json.loads(frame.split(b"data: ")[1])["jobs"][0] == {
                        "id": str(key),
                        "state": "running",
                        "progress": 2,
                        "total": 3,
                    }
            finally:
                lanes.stop.set()
                closed.set()
                await asyncio.gather(*refresh._running.values())

    on(world, run)
