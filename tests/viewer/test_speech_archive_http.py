"""The worker's archive speech report and the Calls pages that use its exact generation."""

import json
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from uuid import UUID

from airsweeper import listen_conversations
from airsweeper.listen import transcript_queue
from tests.viewer import data
from tests.viewer.data import calls
from tests.viewer.test_edits import World, world
from tests.viewer.test_jobs import start
from tests.viewer.test_refresh import load, on

__all__ = ["start", "world"]
pytest_plugins = ["tests.test_listen_search"]

_MODEL = "cohere-transcribe-2"
_PROGRESS = "/api/v1/coverage/speech"
_CALLS = "/api/v1/calls/conversations"
_RED = "Archive speech totals must publish above the live call limit"


def test_archive_speech_worker_publishes_and_rechecks_pages(
    world: World, start, monkeypatch, capsys
):
    pg = world.pg
    recording = data.Recording("speech-worker", "EX-Receiver-1", calls.DAY, calls.CHANNEL)
    for second, name in ((10, "older"), (20, "newer"), (30, "waiting")):
        recording.add("calls", "dmr", **calls.lamp(second, name, source=f"EX-{second}"))
    # Deliberately above the old live-call cap, without creating a file per call.
    for n in range(1001):
        recording.add("calls", "airband-am", 40 + 3 * n, seconds=1, status="audio")
    load(world, recording)
    listen_conversations.rebuild(pg, replica=True)
    transcript_queue.register(pg, "invented")
    heard = {
        Path(mp3).stem.removeprefix("ex-lamp-"): (event, key, uid.hex)
        for mp3, event, key, uid in pg.execute(
            """SELECT c.mp3,e.id,e.event_key,r.uid FROM radio.call c
            JOIN radio.event e ON e.id=c.event_id AND e.kind='call'
            JOIN radio.recording r ON r.id=e.recording_id WHERE c.mp3 IS NOT NULL"""
        )
    }
    for name, score in (("older", 0.25), ("newer", 0.5)):
        pg.execute(
            """INSERT INTO radio.transcript(event_key,model,version,state,text,score,attempts,priority,
            settings,run_started,source,digest) VALUES(%s,%s,'invented','done','Mind the step',
            %s,1,1,'{}',now(),'openvino',%s)""",
            (heard[name][1], _MODEL, score, name),
        )
    client = world.browser()

    def read():
        reply = client.get(_PROGRESS)
        assert reply.status_code == 200, reply.text
        return reply.json()

    def published(previous=None):
        deadline = time.monotonic() + 12
        while True:
            report = read()
            if report.get("generation") not in (None, previous):
                return report
            assert time.monotonic() < deadline, _RED
            time.sleep(0.05)

    start()
    initial = published()
    generation = initial["generation"]
    assert initial["state"] == "current" and initial["as_of"]
    assert initial["models"] == [
        {
            "model": "atc-whisper",
            "done": 0,
            "waiting": 0,
            "not_allowed": 1001,
            "failed": 0,
            "no_speech": 0,
        },
        {"model": _MODEL, "done": 2, "waiting": 1, "not_allowed": 0, "failed": 0, "no_speech": 0},
    ]
    assert client.get("/api/v1/coverage").json()["speech_queue"] == initial
    asked = {"model": _MODEL, "state": "done", "generation": generation}
    query = {"speech": json.dumps(asked), "view": "rows", "limit": 1}

    def page(**extra):
        reply = client.get(_CALLS, params=query | extra)
        assert reply.status_code == 200, reply.text
        return reply.json()

    newest = page()
    assert newest["total"] == 2 and newest["after"]
    [row] = newest["items"]
    assert (row["key"], row["recording"], row["sound"], row["speech"]["score"]) == (
        *heard["newer"][1:],
        True,
        0.5,
    )
    older = page(after=newest["after"])
    assert older["marker"] == newest["marker"] and older["after"] is None
    [row] = older["items"]
    assert (row["key"], row["speech"]["score"]) == (heard["older"][1], 0.25)
    counted = client.get(_CALLS + "/count", params=query | {"marker": newest["marker"]})
    assert counted.json() == {"count": 2, "state": "exact", "after": None}
    freeze = {"speech": asked, "view": "rows", "marker": newest["marker"]}
    frozen = client.post(_CALLS + "/freeze", json=freeze)
    assert frozen.status_code == 200 and frozen.json()["items"] == 2, frozen.text

    # A source write cannot keep a once-clear row or its score/playability visible.
    # The complete totals stay as-of the last worker run, not a partial recount.
    pg.execute("UPDATE radio.call SET restricted=true WHERE event_id=%s", (heard["older"][0],))
    omitted = page(after=newest["after"])
    assert omitted["items"] == [] and omitted["total"] == 2 and omitted["complete"]
    assert read() == initial
    assert client.post(_CALLS + "/freeze", json=freeze).status_code == 410

    # Hold a previous-generation row so retirement, not the source scan, times
    # out. New cache rows and the new total must roll back together.
    from airsweeper.viewer.refresh import speech

    monkeypatch.setattr(speech, "_TIMEOUT", 1.0)
    with pg.transaction():
        assert pg.execute(
            "SELECT event FROM viewer_derived.speech_unit WHERE generation=%s LIMIT 1 FOR UPDATE",
            (UUID(generation),),
        ).fetchone()
        with ThreadPoolExecutor(max_workers=1) as pool:
            retry = pool.submit(on, world, speech.rebuild)
            deadline = time.monotonic() + 8
            while True:
                pg.execute("SELECT pg_stat_clear_snapshot()")
                if pg.execute(
                    """SELECT EXISTS(SELECT FROM pg_stat_activity WHERE wait_event_type='Lock'
                        AND query LIKE 'DELETE FROM viewer_derived.speech_unit%')"""
                ).fetchone()[0]:
                    break
                assert not retry.done() and time.monotonic() < deadline, "Retirement never waited"
                time.sleep(0.02)
            # The edit transaction has already written the next totals, but no
            # reader may see them before its whole worklist commits.
            assert read() == initial
            on(world, speech.rebuild)  # another recount must not wait or publish
            assert not retry.done()
            retry.result(timeout=8)
    assert "speech recount timed out; keeping last totals" in capsys.readouterr().err
    assert read() == initial
    assert pg.execute("SELECT DISTINCT generation FROM viewer_derived.speech_unit").fetchall() == [
        (UUID(generation),)
    ]

    start()  # a fresh real worker runs the timer immediately
    recovered = published(generation)
    [general] = [model for model in recovered["models"] if model["model"] == _MODEL]
    assert (general["done"], general["not_allowed"]) == (1, 1)
    assert client.get(_CALLS, params=query | {"after": newest["after"]}).status_code == 410
    assert pg.execute("SELECT DISTINCT generation FROM viewer_derived.speech_unit").fetchall() == [
        (UUID(recovered["generation"]),)
    ]
