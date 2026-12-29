"""Queue totals on a disposable search copy, using the viewer's read-only role."""

from __future__ import annotations

import asyncio
from uuid import uuid4

import pytest
from psycopg.errors import InsufficientPrivilege

from airsweeper.viewer import jobs
from airsweeper.viewer.db import Database
from airsweeper.viewer.operations import queue_counts
from tests.viewer.test_edits import World, world

pytest_plugins = ["tests.test_listen_search"]
__all__ = ["world"]


async def snapshot(world: World) -> dict[str, dict[str, int] | None]:
    db = Database(world.settings.read_dsn)
    await db.open()
    try:
        async with db.read() as conn:
            return await queue_counts(conn)
    finally:
        await db.close()


def test_pause_fences_a_worker_and_releases_the_same_job(world: World) -> None:
    client = world.browser()
    number = world.run(lambda conn: jobs.add(conn, "edit", {"set": 123}))
    first, second = uuid4(), uuid4()
    assert world.run(lambda conn: jobs.claim(conn, first, "quick")) == number
    path = f"/api/v1/operations/jobs/{number}"
    [pause] = client.get("/api/v1/operations/queues").json()["jobs"]
    task = {"action": "pause", "version": pause["version"]}
    # A completed step advances the bookmark after the page offered Pause.
    world.pg.execute("UPDATE viewer.job SET progress=1,place=7 WHERE id=%s", (number,))
    assert client.post(path, json=task).status_code == 200
    assert world.run(lambda conn: jobs.step(conn, number, first)) is False
    assert world.pg.execute("SELECT progress,place FROM viewer.job").fetchone() == (1, 7)
    assert world.run(lambda conn: jobs.claim(conn, second, "quick")) is None
    [resume] = client.get("/api/v1/operations/queues").json()["jobs"]
    assert resume["action"] == "resume"
    assert (
        client.post(path, json={"action": "resume", "version": resume["version"]}).status_code
        == 200
    )
    assert client.post(path, json=task).status_code == 409
    assert world.run(lambda conn: jobs.claim(conn, second, "quick")) == number
    spec, tries = world.pg.execute("SELECT spec,tries FROM viewer.job").fetchone()
    assert spec.pop("_control") == resume["version"]
    assert (spec, tries) == ({"set": 123}, 1)


def test_retry_preserves_private_clip_inputs(world: World) -> None:
    client = world.browser()
    number = world.pg.execute("""INSERT INTO viewer.job(kind,spec,state,progress,tries)
        VALUES ('clip_decode','{"private":1}','failed',2,5) RETURNING id""").fetchone()[0]
    world.pg.execute(
        "INSERT INTO viewer.clip_run(job,recording,item_key,answer) VALUES(%s,%s,'example','{}')",
        (number, uuid4()),
    )
    reply = client.get("/api/v1/operations/queues")
    assert "private" not in reply.text
    [retry] = reply.json()["jobs"]
    assert retry["action"] == "retry"
    path = f"/api/v1/operations/jobs/{number}"
    task = {"action": "retry", "version": retry["version"]}
    assert client.post(path, json=task).status_code == 200
    assert client.post(path, json=task).status_code == 409
    state, spec, progress, tries, answer = world.pg.execute(
        "SELECT state,spec,progress,tries,answer FROM viewer.job JOIN viewer.clip_run ON job=id"
    ).fetchone()
    assert spec.pop("_control") == retry["version"]
    assert (state, spec, progress, tries, answer) == ("waiting", {"private": 1}, 0, 0, None)


def test_optional_queues(world: World) -> None:
    world.pg.execute("""ALTER TABLE radio.harvest_job RENAME TO old_jobs;
        ALTER VIEW radio.call_transcript RENAME TO old_transcripts;
        ALTER TABLE radio.embedding_send RENAME TO old_sends""")
    assert asyncio.run(snapshot(world)) == {
        "viewer": {},
        "harvest": None,
        "harvest_control": {},
        "transcription": None,
        "embeddings": None,
    }
    world.pg.execute("REVOKE SELECT ON viewer.job FROM example_read")
    with pytest.raises(InsufficientPrivilege):
        asyncio.run(snapshot(world))


def test_queue_load(world: World) -> None:
    world.load("example", ("invented", 1))
    world.pg.execute("""
        INSERT INTO viewer.job(kind,spec) SELECT 'example','{}' FROM generate_series(1,1000);
        INSERT INTO viewer.job(kind,spec,state,error) VALUES('example','{}','failed','private');
        INSERT INTO radio.harvest_plan(plan) VALUES('example');
        INSERT INTO radio.harvest_job(plan,ordinal,cost,memory_mib,threads,state)
        SELECT 'example',n,1,1,1,CASE WHEN n=1 THEN 'error' ELSE 'ready' END
        FROM generate_series(1,500) n;
        INSERT INTO radio.harvest_control(plan,node,mode) VALUES('example','','pause');
        INSERT INTO radio.call(event_id,status,mp3,observed_encrypted,observed_available,restricted)
        SELECT id,'audio','example.mp3',false,true,false FROM radio.event;
        INSERT INTO radio.transcript_model(model,version,settings,run_started,source)
        VALUES('example','1','{}',now(),'example');
        INSERT INTO radio.embedding_send(model,text_hash,kind,tokens,dollars,reserved)
        SELECT n,md5('example')::uuid,'query',1,0,now() FROM generate_series(1,2) n;
        INSERT INTO radio.embedding(model,text_hash,vec) VALUES(1,md5('example')::uuid,'[1,0]')
    """)
    assert asyncio.run(snapshot(world)) == {
        "viewer": {"waiting": 1000, "failed": 1},
        "harvest": {"ready": 499, "error": 1},
        "harvest_control": {"pause": 1},
        "transcription": {"waiting": 1},
        "embeddings": {"done": 1, "reserved": 1},
    }
