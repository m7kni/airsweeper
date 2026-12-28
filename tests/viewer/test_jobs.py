"""Bulk edits, restarts and two workers, with real worker processes. All rows are invented."""

from __future__ import annotations

import multiprocessing
import os
import signal
import socket
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from typing import Any
from uuid import uuid4

import pytest
from starlette.testclient import TestClient

from airsweeper.viewer import jobs, worker
from airsweeper.viewer.edits import bulk, store
from tests.viewer.test_edits import World, change, nine, world

pytest_plugins = ["tests.test_listen_search"]
__all__ = ["world"]

MANY = 3 * store.BATCH + 7


@pytest.fixture
def start(world: World) -> Iterator[Callable]:
    running = []

    def run() -> Any:
        context = multiprocessing.get_context("spawn")
        process = context.Process(target=worker.main, args=(world.settings,))
        process.start()
        running.append(process)
        return process

    yield run
    for process in running:
        process.kill()
        process.join(20)


def many(world: World) -> None:
    """Copy one loaded item many times, each with its own key."""
    nine(world)
    world.pg.execute(
        """INSERT INTO radio.event(t,sample_start,freq_hz,uid,event_key_bytes,recording_id,protocol_id,
            decoder_id,kind,checked)
        SELECT t+n*interval '10 seconds',n,200000,left(k,32)::uuid,decode(k,'hex'),recording_id,protocol_id,
            decoder_id,kind,checked
        FROM (SELECT * FROM radio.event ORDER BY id LIMIT 1) e
        CROSS JOIN LATERAL (SELECT n,md5('a'||n)||md5('b'||n) AS k FROM generate_series(1,%s) n) x""",
        (MANY,),
    )


def begin(world: World, client: TestClient, where: Any = "e.freq_hz=200000") -> dict[str, Any]:
    selection, count = world.run(lambda conn: bulk.freeze(conn, where))
    body = {"kind": "tag", "tag": "wrong", "value": True, "selection": str(selection)}
    reply = client.post("/api/v1/changes", json=body)
    assert reply.status_code == 202, reply.text
    return reply.json() | {"count": count}


def until(client: TestClient, job: str, true: Callable[[dict], bool]) -> dict[str, Any]:
    end = time.monotonic() + 40
    while True:
        found = client.get(f"/api/v1/jobs/{job}").json()
        if true(found):
            return found
        assert time.monotonic() < end, f"gave up waiting: {found}"
        time.sleep(0.02)


def finished(job: dict) -> bool:
    return job["state"] in ("done", "failed", "cancelled")


def count(world: World, table: str) -> int:
    return world.pg.execute(f"SELECT count(*) FROM viewer.{table}").fetchone()[0]


def hold(world: World):
    """Stop every edit until the end of the block, by taking the lock that each needs."""
    transaction = world.pg.transaction()
    transaction.__enter__()
    world.pg.execute("SELECT pg_advisory_xact_lock(%s)", (store._LOCK,))
    return transaction


def test_a_bulk_edit_keeps_to_its_list(world: World, start: Callable) -> None:
    nine(world)
    client = world.browser()
    made = begin(world, client, "e.freq_hz=100000")
    assert made["count"] == 9
    world.load("late", ("invented late", 40))
    start()
    job = until(client, made["job"], finished)
    assert (job["state"], job["progress"], job["total"]) == ("done", 9, 9)
    assert world.tagged("wrong") == [f"invented {n}" for n in range(9)]
    shown = client.get(f"/api/v1/changes/{made['id']}").json()
    assert (shown["summary"], shown["job"]) == ("9 of 9 changed", made["job"])


def test_stop_in_the_middle_and_restart(world: World, start: Callable) -> None:
    many(world)
    client = world.browser()
    made = begin(world, client)
    first = start()
    until(client, made["job"], lambda job: job["progress"] > 0)
    held = hold(world)
    first.kill()
    first.join(20)
    held.__exit__(None, None, None)
    half = client.get(f"/api/v1/jobs/{made['job']}").json()
    assert (half["state"], half["total"]) == ("running", MANY)
    assert 0 < half["progress"] < MANY
    assert count(world, "change") == count(world, "edit") == half["progress"]
    assert client.post(f"/api/v1/changes/{made['id']}/undo", json={}).status_code == 409

    world.pg.execute("UPDATE viewer.job SET lease=now()")  # as if its lease had run out
    start()
    job = until(client, made["job"], finished)
    print(f"stopped at {half['progress']} of {MANY}, then {job['progress']} {job['state']}")
    assert (job["state"], job["progress"]) == ("done", MANY)
    assert count(world, "change") == count(world, "edit") == MANY
    shown = client.get(f"/api/v1/changes/{made['id']}").json()
    assert shown["summary"] == f"{MANY} of {MANY} changed"

    # An undo of this size is a job too.
    undo = client.post(f"/api/v1/changes/{made['id']}/undo", json={})
    assert undo.status_code == 202
    assert until(client, undo.json()["job"], finished)["progress"] == MANY
    assert count(world, "edit") == 0
    shown = client.get(f"/api/v1/changes/{made['id']}").json()
    assert shown["summary"] == f"{MANY} of {MANY} undone"
    assert shown["attempts"][0]["changed"] == MANY


def test_a_polite_stop_gives_the_job_back(world: World, start: Callable) -> None:
    many(world)
    client = world.browser()
    made = begin(world, client)
    first = start()
    until(client, made["job"], lambda job: job["progress"] > 0)
    held = hold(world)
    first.terminate()
    time.sleep(0.5)
    held.__exit__(None, None, None)
    first.join(20)
    assert first.exitcode == 0
    assert client.get(f"/api/v1/jobs/{made['job']}").json()["state"] == "waiting"
    start()
    assert until(client, made["job"], finished)["progress"] == MANY
    assert count(world, "change") == MANY


def test_two_workers(world: World, start: Callable) -> None:
    many(world)
    client = world.browser()
    start()
    start()
    made = [begin(world, client), begin(world, client, "e.freq_hz=100000")]
    for one in made:
        job = until(client, one["job"], finished)
        assert (job["state"], job["progress"]) == ("done", one["count"])
    assert count(world, "change") == MANY + 9


def test_a_job_has_one_owner(world: World) -> None:
    nine(world)
    client = world.browser()
    made = begin(world, client, "e.freq_hz=100000")
    one, two = uuid4(), uuid4()
    number = world.run(lambda conn: jobs.claim(conn, one, "quick"))
    assert str(number) == made["job"]
    assert world.run(lambda conn: jobs.claim(conn, two, "quick")) is None
    assert world.run(lambda conn: jobs.claim(conn, two, "slow")) is None
    world.pg.execute("UPDATE viewer.job SET lease=now()")
    assert world.run(lambda conn: jobs.claim(conn, two, "quick")) == number
    # The first worker wakes up late. It must not add anything.
    assert world.run(lambda conn: jobs.step(conn, number, one)) is False
    assert count(world, "change") == 0
    assert world.run(lambda conn: jobs.step(conn, number, two)) is False
    assert count(world, "change") == 9
    assert client.get(f"/api/v1/jobs/{number}").json()["state"] == "done"


def test_a_job_that_always_kills_its_worker_ends(world: World) -> None:
    nine(world)
    client = world.browser()
    made = begin(world, client, "e.freq_hz=100000")
    for _ in range(jobs.TRIES + 1):
        world.run(lambda conn: jobs.claim(conn, uuid4(), "quick"))
        world.pg.execute("UPDATE viewer.job SET lease=now()")
    job = client.get(f"/api/v1/jobs/{made['job']}").json()
    assert job["state"] == "failed" and job["error"]
    assert world.run(lambda conn: jobs.claim(conn, uuid4(), "quick")) is None


def test_a_broken_job_does_not_stop_the_next(world: World, start: Callable) -> None:
    nine(world)
    client = world.browser()
    broken = world.run(lambda conn: jobs.add(conn, "edit", {"set": "not a number"}))
    made = begin(world, client, "e.freq_hz=100000")
    start()
    assert until(client, str(broken), finished)["state"] == "failed"
    assert until(client, made["job"], finished)["state"] == "done"


def test_cancel(world: World, start: Callable) -> None:
    many(world)
    client = world.browser()
    waiting = begin(world, client)
    reply = client.post(f"/api/v1/jobs/{waiting['job']}/cancel", json={})
    assert reply.json()["state"] == "cancelled"
    made = begin(world, client)
    start()
    until(client, made["job"], lambda job: job["progress"] > 0)
    client.post(f"/api/v1/jobs/{made['job']}/cancel", json={})
    job = until(client, made["job"], finished)
    assert job["state"] == "cancelled" and 0 < job["progress"] < MANY
    done = job["progress"]
    assert count(world, "edit") == done
    # What it did is in the history and can be undone.
    shown = client.get(f"/api/v1/changes/{made['id']}").json()
    assert shown["summary"] == f"{done} of {MANY} changed"
    undo = client.post(f"/api/v1/changes/{made['id']}/undo", json={}).json()
    if undo.get("job"):
        until(client, undo["job"], finished)
    assert count(world, "edit") == 0
    assert [one["id"] for one in client.get("/api/v1/jobs").json()["jobs"]][-1] == waiting["job"]


def test_items_that_went_away_can_be_tried_again(world: World, start: Callable) -> None:
    keys = nine(world)
    client = world.browser()
    made = begin(world, client, "e.freq_hz=100000")
    world.load("nine", *((f"invented {n}", n) for n in range(7)), version="2")
    start()
    until(client, made["job"], finished)
    shown = client.get(f"/api/v1/changes/{made['id']}").json()
    assert (shown["summary"], shown["counts"]["failed"]) == ("7 of 9 changed", 2)
    assert {row["key"] for row in shown["failures"]} == set(keys[7:])
    change(client, "tag", None, keys[0], tag="wrong")

    world.load("nine", *((f"invented {n}", n) for n in range(9)), version="3")
    again = client.post(f"/api/v1/changes/{made['id']}/retry", json={}).json()
    job = until(client, again["job"], finished)
    assert (job["progress"], job["total"]) == (2, 2)
    shown = client.get(f"/api/v1/changes/{made['id']}").json()
    assert (shown["summary"], shown["counts"]["failed"]) == ("9 of 9 changed", 0)
    assert world.tagged("wrong") == [f"invented {n}" for n in range(1, 9)]
    assert client.post(f"/api/v1/changes/{made['id']}/retry", json={}).status_code == 409


def queue(client: TestClient, selection: Any, value: Any, status: int = 202, **more: Any) -> Any:
    body = {"kind": "note", "value": value, "selection": str(selection), **more}
    reply = client.post("/api/v1/changes", json=body)
    assert reply.status_code == status, reply.text
    return reply.json()


def notes(world: World) -> dict[str, Any]:
    return {text: value for kind, _, value, text in world.edits() if kind == "note"}


def test_a_bulk_note_leaves_what_was_saved_meanwhile(world: World, start: Callable) -> None:
    keys = nine(world)
    one, two = world.browser(), world.browser()
    change(one, "note", "seen", keys[0])
    change(one, "note", "seen too", keys[1])
    older = change(one, "note", "newest", keys[2])
    change(one, "note", "bulk", keys[3])
    selection, _ = world.run(lambda conn: bulk.freeze(conn, "e.freq_hz=100000"))
    # Another browser saves after the list was shown, both before and after it is confirmed.
    change(two, "note", "mine 1", keys[1], was="seen too")
    made = queue(one, selection, "bulk")
    late = change(two, "note", "mine 5", keys[5])
    change(two, "note", None, keys[2], was="newest")
    assert older["summary"] == "1 of 1 changed"
    start()
    assert until(one, made["job"], finished)["state"] == "done"

    kept = {"invented 1": "mine 1", "invented 5": "mine 5"}
    left = {f"invented {n}": "bulk" for n in (0, 3, 4, 6, 7, 8)}
    assert notes(world) == kept | left
    shown = one.get(f"/api/v1/changes/{made['id']}").json()
    assert shown["counts"]["failed"] == 3
    assert {row["key"]: row["current"] for row in shown["failures"]} == {
        keys[1]: "mine 1",
        keys[2]: None,
        keys[5]: "mine 5",
    }
    assert {row["problem"] for row in shown["failures"]} == {"It was changed later."}

    # Trying again still leaves them, until the later change is out of the way.
    one.post(f"/api/v1/changes/{late['id']}/undo", json={})
    again = one.post(f"/api/v1/changes/{made['id']}/retry", json={}).json()
    assert until(one, again["job"], finished)["state"] == "done"
    assert notes(world) == left | {"invented 1": "mine 1", "invented 5": "bulk"}
    one.post(f"/api/v1/changes/{made['id']}/undo", json={})
    assert notes(world) == {"invented 0": "seen", "invented 1": "mine 1", "invented 3": "bulk"}


def test_a_bulk_note_checks_the_value_it_was_given(world: World, start: Callable) -> None:
    keys = nine(world)
    client = world.browser()
    change(client, "note", "a", keys[0])
    change(client, "note", "b", keys[1])
    selection, _ = world.run(lambda conn: bulk.freeze(conn, "e.freq_hz=100000"))
    start()
    made = queue(client, selection, "c", was="a")
    until(client, made["job"], finished)
    assert notes(world) == {"invented 0": "c", "invented 1": "b"}
    empty = queue(client, selection, "d", was=None)
    until(client, empty["job"], finished)
    assert notes(world) == {"invented 0": "c", "invented 1": "b"} | {
        f"invented {n}": "d" for n in range(2, 9)
    }


def test_the_reply_says_how_many_notes_a_bulk_edit_replaces(world: World) -> None:
    keys = nine(world)
    client = world.browser()
    change(client, "note", "a", keys[0])
    change(client, "note", "b", keys[1])
    selection, _ = world.run(lambda conn: bulk.freeze(conn, "e.freq_hz=100000"))
    assert queue(client, selection, "b")["replaces"] == 1


def nine_again(world: World, version: str, *seconds: float) -> dict[str, str]:
    """Load the nine again, each where "seconds" says. A negative one is missing."""
    rows = ((f"invented {n}", second) for n, second in enumerate(seconds) if second >= 0)
    return world.load("nine", *rows, version=version)


def test_an_edited_item_that_went_away_is_not_reported_as_done(
    world: World, start: Callable
) -> None:
    keys = nine(world)
    client = world.browser()
    change(client, "tag", True, keys[1], keys[8], tag="keep")
    selection, _ = world.run(lambda conn: bulk.freeze(conn, "e.freq_hz=100000"))
    made = queue(client, selection, "bulk")
    # One edited item has moved and another has gone, and the worker has not looked yet.
    nine_again(world, "2", 0, 1.05, 2, 3, 4, 5, 6, 7, -1)
    start()
    until(client, made["job"], finished)
    shown = client.get(f"/api/v1/changes/{made['id']}").json()
    assert (shown["summary"], shown["counts"]["failed"]) == ("8 of 9 changed", 1)
    [left] = shown["failures"]
    assert (left["key"], left["problem"]) == (keys[8], "This item is not in the search copy now.")
    assert notes(world) == {f"invented {n}": "bulk" for n in range(8)}

    nine_again(world, "3", 0, 1.05, 2, 3, 4, 5, 6, 7, 8)
    again = client.post(f"/api/v1/changes/{made['id']}/retry", json={}).json()
    until(client, again["job"], finished)
    shown = client.get(f"/api/v1/changes/{made['id']}").json()
    assert (shown["summary"], shown["counts"]["failed"]) == ("9 of 9 changed", 0)
    assert notes(world) == {f"invented {n}": "bulk" for n in range(9)}
    assert world.tagged("keep") == ["invented 1", "invented 8"]


def test_retry_follows_an_item_that_moved(world: World, start: Callable) -> None:
    keys = nine(world)
    client = world.browser()
    change(client, "note", "old", keys[4])
    selection, _ = world.run(lambda conn: bulk.freeze(conn, "e.freq_hz=100000"))
    made = queue(client, selection, "bulk")
    late = change(client, "note", "late", keys[4], was="old")
    start()
    until(client, made["job"], finished)
    nine_again(world, "2", 0, 1, 2, 3, 4.05, 5, 6, 7, 8)
    client.post(f"/api/v1/changes/{late['id']}/undo", json={})
    [left] = client.get(f"/api/v1/changes/{made['id']}").json()["failures"]
    assert left["current"] == "old"
    again = client.post(f"/api/v1/changes/{made['id']}/retry", json={}).json()
    until(client, again["job"], finished)
    assert notes(world) == {f"invented {n}": "bulk" for n in range(9)}


def test_a_bulk_edit_while_the_search_copy_is_away(world: World, start: Callable) -> None:
    nine(world)
    client = world.browser()
    selection, _ = world.run(lambda conn: bulk.freeze(conn, "e.freq_hz=100000"))
    made = queue(client, selection, "bulk")
    world.pg.execute("DROP SCHEMA radio CASCADE")
    start()
    assert until(client, made["job"], finished)["state"] == "done"
    assert client.get(f"/api/v1/changes/{made['id']}").json()["counts"]["failed"] == 9
    world.pg.execute("CREATE SCHEMA radio")
    world.build()
    nine(world)
    again = client.post(f"/api/v1/changes/{made['id']}/retry", json={}).json()
    until(client, again["job"], finished)
    assert notes(world) == {f"invented {n}": "bulk" for n in range(9)}


def test_the_command_keeps_a_worker(world: World) -> None:
    nine(world)
    client = world.browser()
    with socket.socket() as free:
        free.bind(("127.0.0.1", 0))
        port = free.getsockname()[1]
    with world.config.open("a") as config:
        config.write(f"port = {port}\n")

    def children(server: subprocess.Popen) -> list[int]:
        found = subprocess.run(
            ["pgrep", "-P", str(server.pid), "-f", "spawn_main"],
            capture_output=True,
            text=True,
            check=False,
        )
        return [int(line) for line in found.stdout.split()]

    command = [sys.executable, "-m", "airsweeper.cli", "viewer", "--config", str(world.config)]
    with subprocess.Popen(command) as server:
        try:
            made = begin(world, client, "e.freq_hz=100000")
            assert until(client, made["job"], finished)["state"] == "done"
            [old] = children(server)
            os.kill(old, signal.SIGKILL)
            again = begin(world, client, "e.freq_hz=100000")
            assert until(client, again["job"], finished)["state"] == "done"
            [new] = children(server)
            assert new != old
            # Even a server that cannot say goodbye must not leave its worker behind.
            server.kill()
            end = time.monotonic() + 20
            while _alive(new):
                assert time.monotonic() < end, "the worker outlived its server"
                time.sleep(0.1)
        finally:
            server.kill()


def _alive(number: int) -> bool:
    found = subprocess.run(
        ["ps", "-o", "stat=", "-p", str(number)], capture_output=True, text=True, check=False
    )
    return bool(found.stdout.strip()) and not found.stdout.startswith("Z")


def test_the_worker_follows_a_load(world: World, start: Callable) -> None:
    keys = nine(world)
    client = world.browser()
    change(client, "note", "moved", keys[1])
    world.load("nine", *((f"invented {n}", n + 0.05) for n in range(9)), version="2")
    start()
    end = time.monotonic() + 30
    while client.get("/api/v1/changes").json()["changes"][0]["source"] != "worker":
        assert time.monotonic() < end, "the worker did not look"
        time.sleep(0.1)
    assert world.edits() == [("note", "", "moved", "invented 1")]
