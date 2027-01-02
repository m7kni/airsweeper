"""Compare the Coverage API and the speech queue on invented calls."""

import json
import re
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from time import perf_counter

import pytest
from jsonschema import Draft202012Validator
from psycopg import errors
from starlette.testclient import TestClient

from airsweeper import listen_conversations, listen_search
from airsweeper.listen import transcript_queue
from airsweeper.listen.speech_backend import TEXT_REJECTED
from airsweeper.viewer import create_app
from tests.viewer import data
from tests.viewer.contract import _exact
from tests.viewer.data import calls, servers
from tests.viewer.test_app import settings
from tests.viewer.test_edits import EVENT_READS, World, world
from tests.viewer.test_refresh import catch_up, load, on

__all__ = ["world"]
pytest_plugins = ["tests.test_listen_search"]

AIR = "atc-whisper"
GENERAL = "cohere-transcribe-2"
PROGRESS = "/api/v1/coverage/speech"


def test_speech_progress_loader_only(postgres, tmp_path: Path) -> None:
    pg, dsn = postgres
    listen_search.initialise(pg)
    transcript_queue.register(pg, "invented")
    config = settings(tmp_path, dsn=servers.reader(pg, dsn.read_text()))
    with TestClient(create_app(config), "http://localhost") as client:
        reply = client.get(PROGRESS)
        assert reply.status_code == 200, "Speech progress must load without viewer tables"
        assert reply.json() == {"state": "unavailable", "models": []}


def test_coverage_speech_matches_queue(world: World, monkeypatch) -> None:
    pg = world.pg
    first = data.Recording("speech-status", "EX-Receiver-1", calls.DAY, calls.CHANNEL)
    for second, name in enumerate(
        (
            "source",
            "rejected",
            "spent",
            "retry",
            "clear",
            "unknown",
            "unclear",
            "restricted",
            "missing",
            "ungrouped",
        ),
        start=1,
    ):
        first.add("calls", "dmr", **calls.lamp(second * 10, name, source=f"EX-{second}"))
    for second, name in ((15, "air"), (25, "quiet")):
        first.add("calls", "airband-am", second, seconds=4, status="audio", file=f"{name}.mp3")
    load(world, first)
    listen_conversations.rebuild(pg, replica=True)
    audio = {
        Path(path).stem.removeprefix("ex-lamp-"): event
        for event, path in pg.execute("SELECT event_id,mp3 FROM call")
    }
    historical = [audio[name] for name in ("clear", "unknown", "unclear")]
    pg.execute(
        """UPDATE call SET historical_reason='accepted_without_observations',
            observed_encrypted=NULL,observed_available=NULL WHERE event_id=ANY(%s)""",
        (historical,),
    )
    for name, fields in (
        ("clear", '{"encrypted":false}'),
        ("unknown", "{}"),
        ("unclear", '{"encrypted":true}'),
    ):
        pg.execute("UPDATE event SET fields=%s::jsonb WHERE id=%s", (fields, audio[name]))
    pg.execute("UPDATE call SET mp3=NULL WHERE event_id=%s", (audio["missing"],))
    transcript_queue.register(pg, "invented")
    client = world.browser()
    path = "/api/v1/coverage"

    def report():
        response = client.get(path)
        assert response.status_code == 200, response.text
        return response.json()

    def expect(waiting: int, done: int, not_allowed: int, *, failed: int = 2):
        reply = report()
        assert "speech_queue" in reply, "coverage omits per-model speech status"
        models = [
            {"model": AIR, "done": 1, "no_speech": 1, "waiting": 0, "failed": 0, "not_allowed": 0},
            {
                "model": GENERAL,
                "done": done,
                "no_speech": 0,
                "waiting": waiting,
                "failed": failed,
                "not_allowed": not_allowed,
            },
        ]
        assert reply["speech_queue"] == {"state": "current", "models": models}
        assert isinstance(reply["speech"], bool)  # existing meaning-search option
        # The worker CLI combines done and no speech and excludes ineligible units.
        run = subprocess.run(
            [
                sys.executable,
                "-m",
                "airsweeper.listen.openvino_job",
                "--dsn-file",
                str(world.folder / "local"),
                "--status",
            ],
            capture_output=True,
            text=True,
            check=True,
            timeout=15,
        )
        assert json.loads(run.stdout.splitlines()[-1]) == {
            "done": 2 + done,
            "waiting": waiting,
            "failed": failed,
        }
        return reply

    def save(name, model, text=None, failure=None):
        job = next(j for j in transcript_queue.pending(pg, model, 30) if j.event == audio[name])
        assert transcript_queue.save(pg, job, "invented", text, [], failure)

    save("source", GENERAL, "Bring the lantern")
    save("rejected", GENERAL, failure="invalid_audio")
    for _ in range(3):
        save("spent", GENERAL, failure="timeout")
    save("retry", GENERAL, failure="timeout")
    save("quiet", AIR)
    copy = data.Recording("speech-copy", "EX-Receiver-2", calls.DAY, calls.CHANNEL)
    copy.add("calls", "dmr", **calls.lamp(10.05, "copy", source="EX-1"))
    load(world, copy)
    listen_conversations.rebuild(pg, replica=True)
    catch_up(world)
    pg.execute("UPDATE call SET restricted=true WHERE event_id=%s", (audio["restricted"],))
    pg.execute(
        "DELETE FROM conversation_members WHERE call=ANY(%s)", ([*historical, audio["ungrouped"]],)
    )
    save("air", AIR, "Mind the step")
    before = expect(waiting=4, done=0, not_allowed=4)
    assert any(
        row["field"] == "Speech" and row["model"] == AIR and row["waiting"]
        for row in before["rows"]
    ), "the example must have speech that has not reached the word index"

    [job] = [j for j in transcript_queue.pending(pg, GENERAL, 30) if j.reuse]
    assert transcript_queue.save(pg, job, "", None, [], None)
    expect(waiting=3, done=1, not_allowed=4)
    # An old digest is not a valid copy, even with transcript text on both receptions.
    pg.execute(
        "UPDATE transcript SET digest='replaced' WHERE event_key=%s AND model=%s",
        (job.key, GENERAL),
    )
    expect(waiting=4, done=0, not_allowed=4)
    assert transcript_queue.save(pg, job, "", None, [], None)
    pg.execute(
        """INSERT INTO viewer.reception_choice
           SELECT array_agg(e.event_key||r.uid::text ORDER BY e.event_key||r.uid::text),NULL
           FROM call c JOIN event e ON e.id=c.event_id JOIN recording r ON r.id=e.recording_id
           WHERE c.mp3 LIKE '%%ex-lamp-source.mp3' OR c.mp3 LIKE '%%ex-lamp-copy.mp3'"""
    )
    expect(waiting=4, done=1, not_allowed=4)

    document = client.get("/api/v1/openapi.json").json()
    schema = document["paths"][path]["get"]["responses"]["200"]["content"]["application/json"][
        "schema"
    ]
    validator = Draft202012Validator(document).evolve(schema=schema["properties"]["speech_queue"])
    current = report()["speech_queue"]
    validator.validate(current)
    progress = client.get(PROGRESS)
    assert progress.status_code == 200
    assert progress.json() == current
    progress_schema = document["paths"][PROGRESS]["get"]["responses"]["200"]["content"][
        "application/json"
    ]["schema"]
    Draft202012Validator(document).evolve(schema=progress_schema).validate(progress.json())

    from airsweeper.viewer import speech_status

    projection = world.run(speech_status.project)
    assert {
        (unit.key, unit.recording)
        for unit in projection.units
        if unit.model == GENERAL and unit.state == "failed"
    } == set(
        pg.execute(
            """SELECT e.event_key,replace(r.uid::text,'-','') FROM event e JOIN recording r ON r.id=e.recording_id
            WHERE e.kind='call' AND e.id=ANY(%s)""",
            ([audio["rejected"], audio["spent"]],),
        )
    )
    save("retry", GENERAL, failure=TEXT_REJECTED)
    expect(waiting=3, done=1, not_allowed=4, failed=3)
    transcript_queue.register(pg, "invented-second", backend="nvidia")
    expect(waiting=4, done=1, not_allowed=4)
    second = next(
        job
        for job in transcript_queue.pending(pg, GENERAL, 30, version="invented-second")
        if job.event == audio["retry"]
    )
    assert transcript_queue.save(
        pg, second, "invented-second", None, [], TEXT_REJECTED, backend="nvidia"
    )
    expect(waiting=3, done=1, not_allowed=4, failed=3)

    monkeypatch.setattr(speech_status, "_CALL_LIMIT", 2)
    too_large = report()["speech_queue"]
    assert too_large == {"state": "too_large", "models": []}
    validator.validate(too_large)
    assert client.get(PROGRESS).json() == too_large

    async def bounded(conn):
        before = await (await conn.execute(EVENT_READS)).fetchone()
        assert (await speech_status.project(conn)).state == "too_large"
        after = await (await conn.execute(EVENT_READS)).fetchone()
        assert before == after, "speech revisited events after the call probe hit its limit"

    world.run(bounded)


def test_calls_speech_filter(world: World, monkeypatch) -> None:
    from airsweeper.viewer import speech_status

    pg = world.pg
    first = data.Recording("speech-review", "EX-Receiver-1", calls.DAY, calls.CHANNEL)
    for second, name in (
        (10, "zero"), (15, "high"), (30, "low"), (45, "absent"), (60, "old"),
        (75, "stale"), (90, "new"), (105, "quiet"), (120, "failed"), (135, "barred"),
        (150, "file"),
    ):  # fmt: skip
        first.add("calls", "dmr", **calls.lamp(second, name, source=f"EX-{second}"))
    first.add("calls", "airband-am", 160, seconds=4, status="audio", file="air.mp3")
    copy = data.Recording("speech-review-copy", "EX-Receiver-2", calls.DAY, calls.CHANNEL)
    copy.add("calls", "dmr", **calls.lamp(10.05, "copy", source="EX-10"))
    load(world, first)
    load(world, copy)
    listen_conversations.rebuild(pg, replica=True)
    refs = {
        Path(mp3).stem.removeprefix("ex-lamp-"): (key, recording)
        for mp3, key, recording in pg.execute(
            """SELECT c.mp3,e.event_key,replace(r.uid::text,'-','') FROM call c
            JOIN event e ON e.id=c.event_id JOIN recording r ON r.id=e.recording_id"""
        )
    }
    client = world.browser()
    path = "/api/v1/calls/conversations"

    def ask(state=None, *, model=GENERAL, **query):
        speech = {"model": model} | ({"state": state} if state else {})
        return {"speech": json.dumps(speech), "view": "rows", **query}

    def page(**query):
        response = client.get(path, params=query)
        assert response.status_code == 200, "Calls speech filter did not return a page"
        return response.json()

    def refs_of(rows):
        return [(row["key"], row["recording"]) for row in rows]

    unavailable = client.get(path, params=ask("waiting"))
    assert unavailable.status_code == 503, "Calls speech filter did not report unavailable"
    assert unavailable.json()["error"]["code"] == "speech_unavailable"
    transcript_queue.register(pg, "invented")

    def save(name, state, score=None, *, version="invented", text="Invented reading"):
        pg.execute(
            """INSERT INTO radio.transcript (event_key,model,version,state,text,score,failure,
                attempts,priority,settings,run_started,source,digest)
                VALUES(%s,%s,%s,%s,%s,%s,%s,1,1,'{}',now(),'openvino',%s)""",
            (
                refs[name][0],
                GENERAL,
                version,
                state,
                text if state == "done" else None,
                score,
                "invalid_audio" if state == "failed" else None,
                name,
            ),
        )

    for name, score in (("zero", 0), ("high", 0.5), ("low", 0.25), ("absent", None)):
        save(name, "done", score)
    save("copy", "done", 0)
    pg.execute(
        """UPDATE transcript SET settings=jsonb_build_object('copy_of',%s::text,'source_digest','zero')
        WHERE event_key=%s""",
        (refs["zero"][0], refs["copy"][0]),
    )
    save("old", "done", 0, version="earlier")
    save("stale", "done", 0, text="Outdated invented reading")
    save("barred", "done", 0, text="Withheld invented reading")
    save("file", "done", 0, text="Play ex-lamp-file.mp3")
    save("quiet", "no speech")
    save("failed", "failed")
    catch_up(world)
    pg.execute("UPDATE call SET mp3='replaced.mp3' WHERE mp3 LIKE '%ex-lamp-stale.mp3'")
    pg.execute("UPDATE transcript SET settings='{\"audio\":\"old-audio\"}' WHERE digest='stale'")
    pg.execute("UPDATE call SET restricted=true WHERE mp3 LIKE '%ex-lamp-barred.mp3'")

    review = {"model": GENERAL, "version": "invented", "score_below": 0.5}
    query = {"speech": json.dumps(review)}
    newest = page(**query, view="rows", limit=1)
    assert refs_of(newest["items"]) == [refs["low"]]
    assert newest["after"] and newest["total"] == 2
    last = page(**query, view="rows", after=newest["after"], limit=1)
    assert refs_of(last["items"]) == [refs["zero"]]
    assert last["items"][0]["speech"]["score"] == 0
    assert not last["after"] and newest["marker"] == last["marker"]
    cards = page(**query)
    assert refs_of(cards["items"]) == [refs["low"], refs["zero"]]
    members = [member for card in cards["items"] for member in card["members"]]
    assert refs_of(members) == [refs["low"], refs["zero"]]
    assert all(member["sound"] for member in members)
    assert all(card["first_words"] is None and card["found"] is None for card in cards["items"])
    assert page(**(query | {"filter": json.dumps({"recordings": [refs["copy"][1]]})}))["total"] == 0

    for state, names in (
        ("waiting", {"new", "stale"}), ("no_speech", {"quiet"}), ("failed", {"failed"}),
        ("not_allowed", {"barred"}), ("done", {"zero", "high", "low", "absent", "old", "file"}),
    ):  # fmt: skip
        reply = page(**ask(state))
        assert set(refs_of(reply["items"])) == {refs[name] for name in names}
        assert reply["total"] == len(names)
        assert all(
            row["speech"]["state"] == state and row["text"] is None for row in reply["items"]
        )
        assert all("failure" not in row["speech"] for row in reply["items"])
        if state == "not_allowed":
            [barred] = reply["items"]
            assert not barred["sound"] and "score" not in barred["speech"]
    assert refs_of(page(**ask("waiting", model=AIR))["items"]) == [refs["air"]]
    coverage = client.get("/api/v1/coverage").json()["speech_queue"]
    [general] = [model for model in coverage["models"] if model["model"] == GENERAL]
    for state in ("waiting", "failed", "not_allowed", "done", "no_speech"):
        assert general[state] == page(**ask(state))["total"]

    count = client.get(path + "/count", params=query | {"marker": cards["marker"]})
    assert count.json() == {"count": 2, "state": "exact", "after": None}
    frozen = client.post(path + "/freeze", json={"speech": review, "marker": cards["marker"]})
    assert frozen.status_code == 200, frozen.text
    selection = frozen.json()
    assert selection["items"] == 2
    assert set(
        pg.execute(
            """SELECT key,replace(recording::text,'-','') FROM viewer.selection_item WHERE selection=%s""",
            (selection["selection"],),
        )
    ) == {refs["zero"], refs["low"]}
    pg.execute("UPDATE transcript SET score=1 WHERE digest='low'")
    assert (
        client.get(path, params=query | {"view": "rows", "after": newest["after"]}).status_code
        == 410
    )
    assert (
        client.post(
            path + "/freeze", json={"speech": review, "marker": cards["marker"]}
        ).status_code
        == 410
    )

    # The probe must refuse the whole request, not return a plausible but partial zero.
    monkeypatch.setattr(speech_status, "_CALL_LIMIT", 2)
    for url, params in ((path, query), (path + "/count", query)):
        response = client.get(url, params=params)
        assert response.status_code == 409
        assert response.json()["error"]["code"] == "speech_too_large"
    response = client.post(path + "/freeze", json={"speech": review})
    assert response.status_code == 409 and response.json()["error"]["code"] == "speech_too_large"
    assert client.get(path).status_code == 200  # ordinary Calls remains available


def test_archive_recount_has_one_snapshot_and_rechecks_private_calls(
    world: World, monkeypatch, capsys
) -> None:
    from airsweeper.viewer import speech_status
    from airsweeper.viewer.refresh import speech

    pg = world.pg
    first = data.Recording("speech-archive", "EX-Receiver-1", calls.DAY, calls.CHANNEL)
    first.add("calls", "dmr", **calls.lamp(10, "original", source="EX-1"))
    first.add("calls", "dmr", **calls.lamp(20, "conflict", source="EX-2"))
    first.add("calls", "dmr", **calls.lamp(30, "rejected", source="EX-3"))
    first.add("calls", "dmr", **calls.lamp(32, "broken", source="EX-5"))
    first.add("calls", "airband-am", 40, seconds=4, status="audio", file="pilot.mp3")
    later = data.Recording("speech-archive-later", "EX-Receiver-2", calls.DAY, calls.CHANNEL)
    later.add("calls", "dmr", **calls.lamp(10.05, "preferred", source="EX-1"))
    later.add("calls", "dmr", **calls.lamp(35, "barred", source="EX-4"))
    load(world, first)
    load(world, later)
    listen_conversations.rebuild(pg, replica=True)
    audio = {
        Path(mp3).stem.removeprefix("ex-lamp-"): (event, key)
        for mp3, event, key in pg.execute(
            "SELECT c.mp3,e.id,e.event_key FROM call c JOIN event e ON e.id=c.event_id "
            "WHERE c.mp3 IS NOT NULL"
        )
    }
    original, preferred = audio["original"][0], audio["preferred"][0]
    assert pg.execute(
        "SELECT copy_of FROM conversation_members WHERE call=%s", (preferred,)
    ).fetchone() == (original,)
    pg.execute(
        """INSERT INTO viewer.reception_choice
        SELECT array_agg(ref ORDER BY ref),max(ref) FILTER (WHERE id=%s) FROM (
            SELECT e.id,e.event_key||r.uid::text AS ref FROM event e
            JOIN recording r ON r.id=e.recording_id WHERE e.kind='call' AND e.id=ANY(%s)) calls""",
        (preferred, [original, preferred]),
    )
    # A large archive of both waiting and ineligible historical receptions. Insert
    # their metadata in bulk, without inference, audio reads or one file per call.
    fillers = 40_000
    pg.execute(
        """WITH sample AS (SELECT * FROM event WHERE id=%s AND kind='call'), added AS (
            INSERT INTO radio.event(t,freq_hz,uid,event_key_bytes,recording_id,protocol_id,decoder_id,
                kind,checked,seconds,fields)
            SELECT t+n*interval '1 second',freq_hz,k::uuid,decode(k||md5(k),'hex'),recording_id,
                protocol_id,decoder_id,kind,checked,seconds,'{}'::jsonb
            FROM sample CROSS JOIN generate_series(1,%s) n
            CROSS JOIN LATERAL (SELECT md5('invented-speech-'||n) AS k) keys
            RETURNING id,t)
        INSERT INTO radio.call(event_id,mp3,status,restricted,historical_reason)
        SELECT id,CASE WHEN row_number() OVER (ORDER BY t) %% 2=0 THEN 'invented.mp3' END,
            'audio',false,'accepted_without_observations' FROM added""",
        (audio["pilot"][0], fillers),
    )
    pg.execute(
        """INSERT INTO radio.transcript(event_key,model,version,state,text,attempts,priority,
            settings,run_started,source,digest)
        SELECT event_key,%s,'invented-a',CASE WHEN n %% 100=2 THEN 'done' ELSE 'no speech' END,
            CASE WHEN n %% 100=2 THEN 'Invented reading' END,1,1,'{}',now(),'openvino',event_key
        FROM (SELECT e.event_key,row_number() OVER (ORDER BY e.t) AS n
            FROM radio.call c JOIN radio.event e ON e.id=c.event_id AND e.kind='call'
            WHERE c.historical_reason IS NOT NULL) readings WHERE n %% 100 IN (2,4)""",
        (AIR,),
    )
    conflict, barred = audio["conflict"][0], audio["barred"][0]
    pg.execute(
        """UPDATE event e SET uid=a.uid,event_key_bytes=a.event_key_bytes
        FROM event a WHERE e.id=%s AND a.id=%s""",
        (barred, conflict),
    )
    pg.execute("UPDATE call SET restricted=true WHERE event_id=%s", (barred,))
    _, reject_key = audio["rejected"]
    transcript_queue.register(pg, "invented-a")
    transcript_queue.register(pg, "invented-b", backend="nvidia")
    pg.execute(
        """INSERT INTO transcript (event_key,model,version,state,failure,attempts,priority,
        settings,run_started,source,digest) VALUES(%s,%s,'invented-a','failed','rejected_text',3,1,
        '{"rejected_versions":["invented-a"]}',now(),'openvino','invented-rejection')""",
        (reject_key, GENERAL),
    )
    pg.execute(
        """INSERT INTO transcript(event_key,model,version,state,failure,attempts,priority,
            settings,run_started,source,digest) VALUES(%s,%s,'invented-a','failed','invalid_audio',1,1,
            '{}',now(),'openvino','invented-permanent')""",
        (audio["broken"][1], GENERAL),
    )
    pg.execute("ANALYZE radio.hot_event, radio.call, radio.conversation_members, radio.transcript")
    client = world.browser()
    assert client.get(PROGRESS).json() == {"state": "too_large", "models": []}
    pinned = client.get(
        "/api/v1/calls/conversations",
        params={
            "view": "rows",
            "speech": json.dumps({"model": GENERAL, "state": "waiting", "generation": "f" * 32}),
        },
    )
    assert (pinned.status_code, pinned.json()["error"]["code"]) == (410, "list_expired")

    # A second backend can try the audio even after the first rejected it three times.
    async def count(conn):
        return await (await conn.execute(speech_status.RECOUNT, speech_status._params())).fetchone()

    def totals(result):
        models, buckets = result
        assert models == [AIR, GENERAL]
        return {(model, state): total for model, state, total in buckets}

    base = {
        (AIR, "waiting"): fillers // 2 + 1 - 2 * (fillers // 100),
        (AIR, "not_allowed"): fillers // 2,
        (AIR, "done"): fillers // 100,
        (AIR, "no_speech"): fillers // 100,
        (GENERAL, "waiting"): 2,
        (GENERAL, "not_allowed"): 2,
        (GENERAL, "failed"): 1,
    }
    exhausted = base | {(GENERAL, "waiting"): 1, (GENERAL, "failed"): 2}
    assert totals(world.run(count)) == base

    capsys.readouterr()
    on(world, speech.rebuild)
    assert re.fullmatch(
        r"viewer refresh: speech recount published; done=400 waiting=19203 "
        r"no_speech=400 failed=1 not_allowed=20002; elapsed_ms=\d+\n",
        capsys.readouterr().err,
    )
    published = client.get(PROGRESS).json()
    assert published["generation"] and published["as_of"]
    with monkeypatch.context() as shorter:
        shorter.setattr(speech, "_TIMEOUT", 0.05)
        on(world, speech.rebuild)
    assert re.fullmatch(
        r"viewer refresh: speech recount timed out; keeping last totals; elapsed_ms=\d+\n",
        capsys.readouterr().err,
    )
    assert client.get(PROGRESS).json() == published

    # Commit changes throughout the real recount, not between two test snapshots.
    # The single statement must finish without waiting for a quiet source revision.
    started, stop = Event(), Event()
    commits = []

    def writing():
        with servers.connect((world.folder / "local").read_text()) as writer:
            writer.execute("SET statement_timeout='5s'")
            while not stop.is_set():
                writer.execute(
                    """UPDATE radio.transcript SET settings=jsonb_build_object('rejected_versions',%s::text[])
                    WHERE event_key=%s AND model=%s""",
                    (
                        ["invented-a", "invented-b"] if len(commits) % 2 == 0 else ["invented-a"],
                        reject_key,
                        GENERAL,
                    ),
                )
                commits.append(perf_counter())
                started.set()
                stop.wait(0.01)

    async def timed_count(conn):
        before = perf_counter()
        result = await count(conn)
        return before, perf_counter(), totals(result)

    with ThreadPoolExecutor(max_workers=1) as pool:
        writer = pool.submit(writing)
        try:
            assert started.wait(10), "The source writer never committed"
            before, after, counted = world.run(timed_count)
        finally:
            stop.set()
            writer.result(timeout=10)
    during = sum(before < at < after for at in commits)
    assert during > 0, "No source commit during the archive recount"
    assert counted in (base, exhausted)

    async def plan_and_timeout(conn):
        plan = await (
            await conn.execute(
                b"EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) " + speech_status.RECOUNT,
                speech_status._params(),
            )
        ).fetchone()
        with pytest.raises(errors.QueryCanceled):
            async with conn.transaction():
                await conn.execute("SET LOCAL statement_timeout='1ms'")
                await count(conn)
        return plan[0][0]

    plan = world.run(plan_and_timeout)
    print(
        f"speech recount: {fillers + 7} calls, {(after - before) * 1000:.0f} ms with {during} writes; "
        f"EXPLAIN execution {plan['Execution Time']:.0f} ms, planning {plan['Planning Time']:.1f} ms, "
        f"temp blocks written {plan['Plan']['Temp Written Blocks']}"
    )

    def reads(node):
        if "Relation Name" in node and node["Actual Loops"]:
            yield f"{node['Node Type']} {node['Relation Name']} x{node['Actual Loops']}"
        for child in node.get("Plans", []):
            yield from reads(child)

    print("speech recount plan: " + "; ".join(reads(plan["Plan"])))

    async def live(conn):
        return await speech_status.recheck(conn, GENERAL, [original, preferred, conflict, barred])

    fresh = world.run(live)
    assert {event: (u.state, u.playable) for event, u in fresh.items()} == {
        preferred: ("waiting", True),
        conflict: ("not_allowed", False),
        barred: ("not_allowed", False),
    }
    # The archive could still name the preferred copy. A new protection verdict
    # on the other reception must withhold it even without a recount.
    pg.execute("UPDATE call SET restricted=true WHERE event_id=%s", (original,))
    now = world.run(live)
    assert (
        preferred not in now and now[original].state == "not_allowed" and not now[original].playable
    )

    pilot, pilot_key = audio["pilot"]
    pg.execute(
        """INSERT INTO radio.transcript(event_key,model,version,state,text,score,attempts,priority,
            settings,run_started,source,digest) VALUES(%s,%s,'invented-a','done','Mind the step',
            0.25,1,1,'{}',now(),'openvino','invented-pilot')""",
        (pilot_key, AIR),
    )

    async def reading(conn):
        [unit] = (await speech_status.recheck(conn, AIR, [pilot])).values()
        return unit.state, unit.playable, await speech_status.quality(conn, AIR, [unit])

    assert world.run(reading) == ("done", True, {pilot: ("invented-a", 0.25)})
    pg.execute("UPDATE radio.call SET restricted=true WHERE event_id=%s", (pilot,))
    assert world.run(reading) == ("not_allowed", False, {})


def test_speech_selector_http(tmp_path: Path) -> None:
    path = "/api/v1/calls/conversations"
    with TestClient(create_app(settings(tmp_path)), "http://localhost") as client:
        document = client.get("/api/v1/openapi.json").json()
        freeze = document["paths"][path + "/freeze"]["post"]["requestBody"]
        schema = freeze["content"]["application/json"]["schema"]
        check = Draft202012Validator(document).evolve(schema=schema)
        check.validate({"speech": {"model": GENERAL, "version": "invented", "score_below": 0}})
        check.validate({"speech": {"model": GENERAL, "state": "waiting", "generation": "f" * 32}})
        check.validate({"filter": {"kinds": ["call"]}})  # older client request
        for selector in (
            {"state": "waiting"},
            {"model": GENERAL, "state": "no speech"},
            {"model": GENERAL, "state": "waiting", "generation": "wrong"},
            {"model": GENERAL, "generation": "f" * 32},
            {"model": GENERAL, "score_below": 0.25},
            {"model": GENERAL, "version": "invented", "score_below": True},
            {"model": GENERAL, "version": "invented", "score_below": float("nan")},
            {"model": GENERAL, "version": "invented", "state": "failed", "score_below": 0},
        ):
            reply = client.get(path, params={"speech": json.dumps(selector)})
            assert (reply.status_code, reply.json()["error"]["code"]) == (400, "bad_filter")
        for incompatible in ({"q": "said:lantern"}, {"during": "lantern"}, {"sort": "longest"}):
            reply = client.get(
                path, params={"speech": json.dumps({"model": GENERAL})} | incompatible
            )
            assert (reply.status_code, reply.json()["error"]["code"]) == (400, "bad_filter")


def test_speech_worklist_strict_schema(tmp_path: Path) -> None:
    with TestClient(create_app(settings(tmp_path)), "http://localhost") as client:
        document = client.get("/api/v1/openapi.json").json(object_hook=_exact)
    path = "/api/v1/calls/conversations"
    schema = document["paths"][path]["get"]["responses"]["200"]["content"]["application/json"][
        "schema"
    ]
    check = Draft202012Validator(document).evolve(schema=schema)
    at = "2025-01-01T12:00:00Z"
    page = {
        "loading": False,
        "refreshed": at,
        "after": None,
        "marker": "invented",
        "complete": True,
        "searched_back_to": None,
        "empty": None,
        "captured": True,
        "last_recorded": None,
        "notes": [],
        "indexing": False,
        "read": [],
        "filter": {},
        "titles": {},
        "sort": "newest",
    }
    place = {"key": "a" * 64, "recording": "b" * 32, "sound": True}
    common = {
        **place,
        "seconds": 4,
        "type": "dmr",
        "title": "DMR",
        "freq_hz": data.TRUNKED,
        "encrypted": False,
        "protection": "clear",
        "header_only": False,
        "matched": [],
        "tags": [],
    }
    reading = {"model": GENERAL, "state": "done", "version": "invented", "score": 0}
    row = {
        **common,
        "t": at,
        "kind": "call",
        "snr_db": None,
        "checked": "none",
        "frame_type": None,
        "receiver": None,
        "text": None,
        "identities": [],
    }
    card = {
        **common,
        "start": at,
        "calls": 1,
        "matching": 1,
        "transcribed": 1,
        "speakers": [],
        "more_speakers": 0,
        "to": None,
        "some_encrypted": False,
        "first_words": None,
        "found": None,
        "members": [place],
    }
    for view, item in (("rows", row), ("cards", card)):
        work = page | {"view": view, "total": 1}
        assert check.is_valid(work | {"items": [item | {"speech": reading}]}), (
            f"strict Calls schema rejected typed speech {view}"
        )
        assert not check.is_valid(work | {"items": [item]})
        assert not check.is_valid(work | {"items": [item | {"speech": reading, "extra": True}]})
        assert not check.is_valid(work | {"items": [item | {"speech": reading | {"score": "0"}}]})
    check.validate(page | {"items": [card]})  # ordinary card response is unchanged
    assert not check.is_valid(page | {"items": [card | {"speech": reading}]})
