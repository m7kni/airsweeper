"""How much of a busy search copy does opening coverage read?"""

import asyncio
from contextlib import asynccontextmanager
from datetime import timedelta
from time import perf_counter
from typing import Any
from uuid import UUID

import pytest

from airsweeper.viewer import embedding, jobs, meaning, worker
from airsweeper.viewer.api import coverage as coverage_api
from airsweeper.viewer.refresh import coverage, search_items
from tests.viewer import data
from tests.viewer.data.embeddings import MODEL
from tests.viewer.test_edits import EVENT_READS, change
from tests.viewer.test_meaning import BASE, MESSAGE, OPTIONS, SPEECH, browser, world
from tests.viewer.test_refresh import catch_up, frames_for_many, load, on, remove
from tests.viewer.test_search import NOON, transcribe

__all__ = ["browser", "world"]


def test_no_types_no_history():
    """With no permitted types even a large copy has a known empty estimate."""

    class Unread:
        def __getattr__(self, name):
            raise AssertionError("empty type selection still reads history")

    options = {**OPTIONS, "revision": 1, "spent": 0, "allowed": []}
    connection: Any = Unread()
    preview, parts = asyncio.run(meaning.plan(connection, options, scans={}))
    assert not parts and not preview["rows"] and preview["words"] == preview["count"] == 0


def test_embedding_health_matches_the_sender_transcript_passage(world, browser):
    client, received = browser
    assert client.post(
        BASE + "meaning/settings", json=OPTIONS | {"speech": True, "allowed": ["dmr"]}
    ).is_success
    preview = client.get(BASE + "coverage").json()["preview"]
    indexed = client.post(BASE + "meaning/index", json={"quote": preview["quote"]})
    assert indexed.json() == {"indexed": 1} and received == [SPEECH]
    pg = world.pg
    text, document_hash = pg.execute(
        "SELECT text,text_hash FROM radio.document WHERE part='transcript'"
    ).fetchone()
    assert SPEECH in text and text != SPEECH  # The joined document includes a heading.
    assert pg.execute("SELECT text_hash FROM radio.embedding").fetchone()[0] != document_hash
    health = client.get(BASE + "coverage").json()["replica"]
    assert health["matched"] == 1, "coverage counts a vector written by the sender as orphaned"
    assert health["orphaned"] == 0
    # A retained bad vector sharing that same sender key must not count as ready.
    pg.execute("""WITH m AS (
        INSERT INTO radio.embedding_model(name,dimensions) VALUES('invented bad shape',3) RETURNING id
    ) INSERT INTO radio.embedding SELECT text_hash,m.id,'[0,1]'::halfvec FROM radio.embedding CROSS JOIN m""")
    health = client.get(BASE + "coverage").json()["replica"]
    assert (health["matched"], health["orphaned"], health["incompatible"]) == (1, 0, 1)
    assert health["passages"]["transcript"] == {"possible": 1, "matched": 1, "percent": 100}


def test_embedding_health_after_transcript_replacement(world, browser):
    client, received = browser
    pg = world.pg
    reply = lambda: client.get(BASE + "coverage").json()["replica"]
    reading = pg.execute(
        "SELECT event_key,text FROM radio.transcript WHERE model='sample'"
    ).fetchone()
    # Two message occurrences share one vector. Embed the transcript, not its joined document.
    original = data.Recording("repeated-message", "EX-Receiver-2", NOON, data.PAGER)
    original.heard("pocsag", 1, decoded={"text": MESSAGE})
    load(world, original)
    try:
        assert client.post(BASE + "meaning/settings", json=OPTIONS | {"speech": True}).is_success
        preview = client.get(BASE + "coverage").json()["preview"]
        assert client.post(BASE + "meaning/index", json={"quote": preview["quote"]}).json() == {
            "indexed": 2
        }
        assert sorted(received) == sorted([MESSAGE, SPEECH])
        before = reply()
        assert before["models"][0]["texts"] == 2
        pg.execute(
            "UPDATE radio.transcript SET text=%s WHERE event_key=%s AND model='sample'",
            ("The example reading has changed", reading[0]),
        )
        after = reply()
        assert after["models"][0]["texts"] == 2  # older clients still get the stored count
        assert (after.get("matched"), after.get("orphaned")) == (1, 1), (
            "coverage counts stale vectors as indexed"
        )
        assert (before["matched"], before["orphaned"]) == (2, 0)
        assert after["documents"]["transcript"] == {"possible": 1, "matched": 0, "percent": 0}
        assert after["documents"]["message"]["matched"] == 2
        assert after["passages"]["message"]["matched"] == 1
    finally:
        pg.execute(
            "UPDATE radio.transcript SET text=%s WHERE event_key=%s AND model='sample'",
            (reading[1], reading[0]),
        )
        remove(world, original.name)
        catch_up(world)


def test_archive_embedding_health_after_transcript_replacement(world, browser, monkeypatch, capsys):
    client, received = browser
    pg = world.pg
    original = data.Recording("archive-repeated-message", "EX-Receiver-2", NOON, data.PAGER)
    original.heard("pocsag", 1, decoded={"text": MESSAGE})
    load(world, original)
    key, text = pg.execute(
        "SELECT event_key,text FROM radio.transcript WHERE model='sample'"
    ).fetchone()
    primary, secondary = (
        row[0]
        for row in pg.execute(
            """INSERT INTO radio.embedding_model(name,dimensions)
            VALUES('invented',2),('other invented',3) RETURNING id"""
        )
    )

    def replica():
        reply = client.get(BASE + "coverage")
        assert reply.is_success, reply.json()
        return reply.json()["replica"]

    def scheduled():
        return next(
            (
                (interval, tick)
                for interval, tick in jobs.TICKS
                if tick.__module__ == "airsweeper.viewer.refresh.embedding_health"
            ),
            None,
        )

    async def count_archive(db):
        job = scheduled()
        if job is None:
            await coverage._embeddings(db)  # the old viewer updates only stored vector totals
        else:
            interval, tick = job
            assert interval == 300
            await tick(db)

    async def retry_archive(db):
        # Keep the actual worker timer and DB transaction. Gate its sleep so the
        # next scheduled attempt runs immediately after we check the old result.
        job = scheduled()
        assert job is not None
        interval, tick = job
        lanes = worker._Lanes(world.settings)
        paused, retry = asyncio.Event(), asyncio.Event()

        async def between_runs(seconds):
            assert seconds == 300
            if paused.is_set():
                lanes.stop.set()
            else:
                paused.set()
                await retry.wait()

        activity = None
        try:
            with monkeypatch.context() as short:
                short.setattr(lanes, "rest", between_runs)
                with pg.transaction():
                    pg.execute("LOCK viewer_derived.coverage_passage IN ACCESS EXCLUSIVE MODE")
                    with monkeypatch.context() as timeout:
                        timeout.setattr(
                            "airsweeper.viewer.refresh.embedding_health._COUNT_SECONDS", 0.5
                        )
                        activity = asyncio.create_task(lanes._repeat(db, interval, tick))
                        await asyncio.wait_for(paused.wait(), 8)
                assert "a regular check had an error (QueryCanceled)" in capsys.readouterr().err
                assert replica() == before  # a timeout does not publish or move the timestamp
                retry.set()
                await asyncio.wait_for(activity, 8)
        finally:
            if activity is not None and not activity.done():
                activity.cancel()
                await asyncio.gather(activity, return_exceptions=True)

    try:
        assert client.post(BASE + "meaning/settings", json=OPTIONS | {"speech": True}).is_success
        preview = client.get(BASE + "coverage").json()["preview"]
        assert client.post(BASE + "meaning/index", json={"quote": preview["quote"]}).json() == {
            "indexed": 2
        }
        assert sorted(received) == sorted([MESSAGE, SPEECH])
        pg.execute(
            """INSERT INTO radio.embedding
            SELECT md5('archive vector '||n)::uuid,%s,'[0,1]'::halfvec FROM generate_series(1,11050) n
            UNION ALL SELECT text_hash,%s,'[0,1]'::halfvec FROM radio.embedding_send
            WHERE kind='Transcript'""",
            (primary, secondary),
        )
        catch_up(world)
        # A previous report measured document hashes. Never present it as a passage count.
        pg.execute("""INSERT INTO viewer_derived.archive_total(name,as_of,payload)
            VALUES('embedding',now(),'{"documents":{},"document_rows":11053,"models":[]}')""")
        fallback = replica()
        assert fallback["vectors_sampled"] and "health_as_of" not in fallback
        on(world, count_archive)
        before = replica()
        assert not before["vectors_sampled"], "archive vector totals still use a sample"
        assert fallback["health_pending"]
        assert (before["matched"], before["orphaned"], before["incompatible"]) == (2, 11050, 1)
        assert before["passages"]["message"]["matched"] == 1
        assert before["passages"]["transcript"]["matched"] == 1
        assert before["documents"]["message"]["matched"] == 2  # the legacy occurrence count
        assert not before.get("health_pending")
        pg.execute(
            "UPDATE radio.transcript SET text=%s WHERE event_key=%s AND model='sample'",
            ("The invented archive reading has changed", key),
        )
        assert replica() == before  # writes and requests do not recount
        on(world, count_archive)
        assert replica() == before  # do not publish while the passage snapshot is out of date
        on(world, coverage._compare)
        catch_up(world)
        on(world, retry_archive)
        after = replica()
        assert after["health_as_of"] > before["health_as_of"]
        assert (after["matched"], after["orphaned"], after["incompatible"]) == (1, 11052, 0)
        assert after["passages"]["transcript"] == {"possible": 1, "matched": 0, "percent": 0}
        assert {m["name"]: (m["matched"], m["orphaned"]) for m in after["model_health"]} == {
            "invented": (0, 11050),
            "other invented": (0, 1),
            MODEL: (1, 1),
        }
        pg.execute("""DELETE FROM radio.embedding b USING radio.embedding_send s
            WHERE b.model=s.model AND b.text_hash=s.text_hash AND s.kind='Message'""")
        on(world, count_archive)
        assert (replica()["matched"], replica()["orphaned"]) == (0, 11052)
    finally:
        pg.execute(
            "UPDATE radio.transcript SET text=%s WHERE event_key=%s AND model='sample'", (text, key)
        )
        pg.execute("DELETE FROM radio.embedding WHERE model=ANY(%s)", ([primary, secondary],))
        pg.execute("DELETE FROM radio.embedding_model WHERE id=ANY(%s)", ([primary, secondary],))
        if pg.execute("SELECT to_regclass('viewer_derived.archive_total') IS NOT NULL").fetchone()[
            0
        ]:
            pg.execute("DELETE FROM viewer_derived.archive_total WHERE name='embedding'")
        remove(world, original.name)
        catch_up(world)


def test_embedding_health_labels_bounded_counts(world, browser, monkeypatch):
    client, _ = browser
    pg = world.pg
    monkeypatch.setattr(coverage_api, "_HEALTH_LIMIT", 2)
    model = pg.execute(
        "INSERT INTO radio.embedding_model(name,dimensions) VALUES('invented',2) RETURNING id"
    ).fetchone()[0]
    try:
        pg.execute(
            "INSERT INTO radio.embedding SELECT md5(n::text)::uuid,%s,'[0,1]'::halfvec FROM generate_series(1,3) n",
            (model,),
        )
        replica = client.get(BASE + "coverage").json()["replica"]
        assert replica["models"][0]["texts"] == 3
        assert replica["vectors_sampled"] and replica["passages_sampled"]
        assert replica["matched"] == 0 and "orphaned" not in replica
        assert sum(one["possible"] for one in replica["documents"].values()) == 2
    finally:
        pg.execute("DELETE FROM radio.embedding WHERE model=%s", (model,))
        pg.execute("DELETE FROM radio.embedding_model WHERE id=%s", (model,))


def test_hourly_coverage_for_small_copy(world, browser):
    client, _ = browser
    later = data.Recording("next-hour", "EX-Receiver-2", NOON + timedelta(hours=1), data.PAGER)
    later.heard("pocsag", 0, decoded={"text": MESSAGE})
    load(world, later)
    try:
        catch_up(world)
        reply = client.get(BASE + "coverage/gaps", params={"day": "2025-10-27"})
        assert reply.json() == {
            "rows": [
                {
                    "start": "2025-10-27T12:00:00Z",
                    "end": "2025-10-27T13:00:00Z",
                    "ready": 5,
                    "unready": 1,
                },
                {
                    "start": "2025-10-27T13:00:00Z",
                    "end": "2025-10-27T14:00:00Z",
                    "ready": 1,
                    "unready": 0,
                },
            ]
        }
    finally:
        remove(world, later.name)
        catch_up(world)


def test_coverage_reads_less_than_one_pass(world, browser, monkeypatch):
    client, received = browser
    busy = data.Recording("busy", "EX-Receiver-2", NOON, data.PAGER)
    for i in range(4000):
        decoded = {"text": "Please bring the ladder"} if i % 4 == 0 else {"type": "state"}
        busy.heard("pocsag", 100 + i / 2, decoded=decoded)
    load(world, busy)
    try:
        catch_up(world)
        assert client.post(BASE + "meaning/settings", json=OPTIONS).is_success
        db = client.app.app.state.db
        read = db.read
        work = []

        @asynccontextmanager
        async def measure(*args, **kwargs):
            async with read(*args, **kwargs) as conn:
                yield conn
                row = await (await conn.execute(EVENT_READS)).fetchone()
                work.append(row[0])

        monkeypatch.setattr(db, "read", measure)
        report = client.get(BASE + "coverage").json()
        gaps = client.get(BASE + "coverage/gaps").json()
        assert "rows" in report, report
        message = next(r for r in report["rows"] if r["field"] == "Message")
        assert message["possible"] == message["ready"] == 1004
        assert gaps == {"possible": 1006, "ready": 1005}
        assert report["preview"]["words"] == 8 and not received
        assert len(work) == 2 and max(work) < 4000, f"coverage revisited the history: {work}"
        print(f"Event reads at the end of coverage and gaps: {work}")
        assert report["preview"]["rows"][0]["waiting"] == 1001
        edge = client.get(
            BASE + "coverage/gaps",
            params={"from": "2025-10-27T12:01:40Z", "to": "2025-10-27T12:01:42Z"},
        )
        assert edge.json() == {"possible": 1, "ready": 1}
        hour = client.get(BASE + "coverage/gaps", params={"day": "2025-10-27"}).json()
        assert work[-1] < 4000, f"hourly coverage revisited the history: {work[-1]}"
        assert hour == {
            "rows": [
                {
                    "start": "2025-10-27T12:00:00Z",
                    "end": "2025-10-27T13:00:00Z",
                    "ready": 1005,
                    "unready": 1,
                }
            ]
        }
        assert client.get(BASE + "coverage/gaps", params={"day": "2025-10-26"}).json() == {
            "rows": []
        }
        assert client.get(BASE + "coverage/gaps", params={"day": "2025-02-30"}).status_code == 400
        quote = {"quote": report["preview"]["quote"]}
        world.pg.execute("UPDATE radio.event SET encrypted=true WHERE t>='2025-10-27T12:01:40Z'")
        assert client.post(BASE + "meaning/index", json=quote).status_code == 409
        assert not received
        load(world, busy, version="2")
        assert client.get(BASE + "coverage").json()["loading"]
        assert client.get(BASE + "coverage/gaps").json() == {"loading": True}
        assert client.get(BASE + "coverage/gaps", params={"day": "2025-10-27"}).json() == {
            "loading": True
        }
        assert client.post(BASE + "meaning/index", json=quote).status_code == 409
        catch_up(world)
        assert client.post(BASE + "meaning/index", json=quote).json() == {"indexed": 2}
        assert received == ["Please bring the ladder", "Please move the vehicle"]
        current = client.get(BASE + "coverage").json()["preview"]
        assert current["words"] == 0 and current["rows"][0]["ready"] == 1001
    finally:
        remove(world, busy.name)
        catch_up(world)


def test_replacing_the_last_message_clears_passages_without_reading_text(world):
    recording = data.Recording("last-message", "EX-Receiver-2", NOON, data.PAGER)
    recording.heard("pocsag", 1, decoded={"text": "Please bring the ladder"})
    uid = UUID(recording.source["uid"][:32])

    async def refresh(conn):
        await conn.execute("SET LOCAL lock_timeout='300ms'")
        await coverage._recording(conn, uid)
        await coverage._passages(conn, uid)

    def totals():
        return world.pg.execute(
            """SELECT field,sum(items) FROM viewer_derived.coverage_passage
                WHERE recording=%s GROUP BY field""",
            (uid,),
        ).fetchall()

    try:
        load(world, recording)
        world.run(refresh)
        assert totals() == [("Message", 1)]
        recording.rows.clear()
        recording.heard("pocsag", 2, decoded={"type": "state"})
        load(world, recording, version="2")
        with world.pg.transaction():
            world.pg.execute("LOCK radio.document IN ACCESS EXCLUSIVE MODE")
            world.run(refresh)
        assert not totals()
        assert not world.pg.execute(
            "SELECT FROM viewer_derived.coverage_passage WHERE recording=%s", (uid,)
        ).fetchall()
    finally:
        remove(world, recording.name)
        catch_up(world)


def test_daily_limit_skips_newer_passages(world, browser):
    """A day can still pay for the short message behind a full batch of long ones."""
    client, received = browser
    busy = data.Recording("allowance", "EX-Receiver-2", NOON, data.PAGER)
    for i in range(1001):
        text = f"Please send the spare equipment to the team at gate {i % 100}"
        busy.heard("pocsag", 100 + i, decoded={"text": text})
    load(world, busy)
    try:
        catch_up(world)
        assert client.post(BASE + "meaning/settings", json=OPTIONS | {"daily": 4}).is_success
        report = client.get(BASE + "coverage").json()
        assert report["summary"] and not report["loading"]
        preview = report["preview"]
        assert preview["count"] == 1 and preview["tokens"] == 4
        assert preview["too_long"] and not preview["after"] and not received
        assert client.post(BASE + "meaning/index", json={"quote": preview["quote"]}).json() == {
            "indexed": 1
        }
        assert received == [MESSAGE]
        spent = client.get(BASE + "coverage").json()["preview"]
        assert not spent["count"] and spent["too_long"]
    finally:
        remove(world, busy.name)
        catch_up(world)


def test_estimate_continues_through_tied_readings(world, browser, monkeypatch):
    """Carry a partial batch over several pages without revisiting every reading of one call."""
    client, received = browser
    monkeypatch.setattr(embedding, "SCAN", 2)
    busy = data.Recording("partial", "EX-Receiver-2", NOON, data.PAGER)
    short = "Please bring the car"
    busy.heard("pocsag", 50, decoded={"text": short})
    for i in range(1000):
        busy.heard("example", 100 + i, decoded={"type": "state"})
    load(world, busy)
    pg = world.pg
    key = pg.execute("SELECT event_key FROM radio.event WHERE kind='call'").fetchone()[0]
    for i in range(6):
        transcribe(world, key, f"slice-{i}", f"Please bring the car number {i % 5}")
    try:
        on(world, coverage._compare)
        catch_up(world)
        options = OPTIONS | {"daily": 8, "speech": True}
        assert client.post(BASE + "meaning/settings", json=options).is_success
        seen = []
        safe = embedding.sender.safe

        def observe(row, local=False):
            seen.append(row["text"])
            return safe(row, local=local)

        monkeypatch.setattr(embedding.sender, "safe", observe)

        def visit(after):
            seen.clear()
            result = client.get(BASE + "coverage", params={"after": after}).json()["preview"]
            assert len(seen) <= 3
            assert not result["too_long"]  # These readings fit on a fresh day.
            return result

        previous = visit("")["after"]
        assert client.post(BASE + "meaning/settings", json=options).is_success
        assert client.get(BASE + "coverage", params={"after": previous}).status_code == 409
        preview = visit("")
        assert preview["count"] == 1 and preview["after"] and not preview["quote"]
        assert (
            client.post(BASE + "meaning/index", json={"quote": preview["quote"]}).status_code == 409
        )
        for _ in range(3):
            assert preview["after"]
            preview = visit(preview["after"])
        assert not preview["after"] and preview["count"] == 2 and preview["tokens"] == 8
        assert not received
        quote = {"quote": preview["quote"]}
        # A source carried over from the first page must still pass the last reread.
        pg.execute(
            "UPDATE radio.event SET encrypted=true WHERE id IN (SELECT event_id FROM radio.document WHERE text=%s)",
            (short,),
        )
        assert client.post(BASE + "meaning/index", json=quote).status_code == 409 and not received
        pg.execute(
            "UPDATE radio.event SET encrypted=false WHERE id IN (SELECT event_id FROM radio.document WHERE text=%s)",
            (short,),
        )
        assert client.post(BASE + "meaning/index", json=quote).json() == {"indexed": 2}
        assert received == [short, MESSAGE]
        assert client.post(BASE + "meaning/index", json=quote).status_code == 409
    finally:
        pg.execute("DELETE FROM radio.transcript WHERE model LIKE 'slice-%'")
        remove(world, busy.name)
        on(world, coverage._compare)
        catch_up(world)


def test_large_quote_and_listener_totals(world, browser):
    client, received = browser
    report = lambda: client.get(BASE + "coverage").json()
    busy = data.Recording("passages", "EX-Receiver-2", NOON, data.PAGER)
    for i in range(1200):
        word = chr(97 + i // 26 // 26) + chr(97 + i // 26 % 26) + chr(97 + i % 26)
        busy.heard("flex", 100 + i, decoded={"text": f"Please bring the {word}"})
    load(world, busy)
    pg = world.pg
    model = pg.execute(
        "INSERT INTO radio.embedding_model(name,dimensions) VALUES('invented',2) RETURNING id"
    ).fetchone()[0]
    try:
        pg.execute(
            "INSERT INTO radio.embedding SELECT md5(n::text)::uuid,%s,'[0,1]'::halfvec FROM generate_series(1,1100) n",
            (model,),
        )
        catch_up(world)
        settings = OPTIONS | {"daily": 493, "allowed": ["flex"]}
        assert client.post(BASE + "meaning/settings", json=settings).is_success
        first = report()
        assert first["replica"]["models"] == [{"name": "invented", "texts": 1100, "dimensions": 2}]
        assert first["preview"]["words"] == 400 and first["preview"]["rows"][0]["possible"] == 1201
        assert client.post(
            BASE + "meaning/index", json={"quote": first["preview"]["quote"]}
        ).json() == {"indexed": 100}
        assert received[0] == "Please bring the bud" and len(set(received)) == 100
        pg.execute(
            "DELETE FROM radio.embedding WHERE model=%s AND text_hash=md5('1')::uuid", (model,)
        )
        on(world, coverage._compare)
        second = report()
        assert (
            next(m for m in second["replica"]["models"] if m["name"] == "invented")["texts"] == 1099
        )
        assert second["preview"]["words"] == 4 and second["preview"]["rows"][0]["ready"] == 100
    finally:
        pg.execute("DELETE FROM radio.embedding WHERE model=%s", (model,))
        pg.execute("DELETE FROM radio.embedding_model WHERE id=%s", (model,))
        remove(world, busy.name)
        catch_up(world)


def _assert_unique_ranking_uids(pg, receiver):
    duplicates = pg.execute(
        """SELECT 1 FROM radio.event e JOIN radio.recording r ON r.id=e.recording_id
        WHERE r.radio=%s GROUP BY e.recording_id,e.uid HAVING count(*)>1 LIMIT 1""",
        (receiver,),
    )
    assert duplicates.fetchone() is None, "duplicate event UID in ranking fixture"


def test_duplicate_ranking_frame_uid_is_rejected(world):
    pg = world.pg
    receiver = "EX-Receiver-3"  # the invented recording already loaded by world
    with pg.transaction(force_rollback=True):
        frame = pg.execute(
            """INSERT INTO radio.frame(id,t,freq_hz,uid,event_key_bytes,recording_id,
                protocol_id,decoder_id,kind,checked,frame_type)
            SELECT -e.id,e.t,e.freq_hz,e.uid,e.event_key_bytes,e.recording_id,
                e.protocol_id,e.decoder_id,'frame',e.checked,'busy'
            FROM radio.event e JOIN radio.recording r ON r.id=e.recording_id
            WHERE r.radio=%s LIMIT 1""",
            (receiver,),
        )
        assert frame.rowcount == 1
        with pytest.raises(AssertionError, match="duplicate event UID in ranking fixture"):
            _assert_unique_ranking_uids(pg, receiver)


def test_ranking_thousands_of_vectors(world, browser, monkeypatch):
    """The join used to compare every passage with every vector."""
    client, _ = browser
    busy = data.Recording("vectors", "EX-Receiver-2", NOON, data.PAGER)
    for i in range(5000):
        word = "".join(chr(97 + i // 26**n % 26) for n in range(3))
        busy.heard("flex", 100 + i / 2, decoded={"text": f"Please bring the {word}"})
    load(world, busy)
    pg = world.pg
    try:
        catch_up(world)
        settings = OPTIONS | {"allowed": ["flex"]}
        assert client.post(BASE + "meaning/settings", json=settings).is_success
        # Only the new passages get a vector. One has the wrong length.
        model = (MODEL, 1024)  # the dimensions used by the loopback gateway fixture
        pg.execute(
            """INSERT INTO radio.embedding_model(name,dimensions) VALUES(%s,%s)
            ON CONFLICT DO NOTHING""",
            model,
        )
        pg.execute(
            """INSERT INTO radio.embedding(text_hash,model,vec)
            SELECT left(encode(digest,'hex'),32)::uuid,
                (SELECT id FROM radio.embedding_model WHERE name=%s AND dimensions=%s),
                CASE WHEN n=1 THEN '[0,1]'::halfvec
                    ELSE array_cat(ARRAY[n::real,1],array_fill(0::real,ARRAY[1022]))::halfvec END
            FROM (SELECT digest,row_number() OVER (ORDER BY t) n
                FROM viewer_derived.coverage_passage JOIN radio.recording r ON r.uid=recording
                WHERE r.radio='EX-Receiver-2' AND protocol='flex') x""",
            model,
        )
        # On a real copy nearly every event is a frame, so the planner expects few passages.
        # Load through the partitioned parent and check UIDs together instead of routing
        # each row through the event view's duplicate lookups and insert.
        started = perf_counter()
        frames = pg.execute("""INSERT INTO radio.frame(id,t,freq_hz,uid,event_key_bytes,recording_id,protocol_id,
                decoder_id,kind,checked,frame_type)
            SELECT nextval('radio.event_id_seq'),t,freq_hz,left(k,32)::uuid,decode(k,'hex'),
                recording_id,protocol_id,decoder_id,'frame',checked,'busy'
            FROM (SELECT e.* FROM radio.event e JOIN radio.recording r ON r.id=e.recording_id
                    WHERE r.radio='EX-Receiver-2' LIMIT 1) original,
                (SELECT encode(sha256(int8send(n)),'hex') k FROM generate_series(1,600000) n) keys""")
        print(f"Ranking fixture: {frames.rowcount} frames in {perf_counter() - started:.2f}s")
        assert frames.rowcount == 600_000
        _assert_unique_ranking_uids(pg, "EX-Receiver-2")
        pg.execute(
            "ANALYZE radio.hot_event,radio.frame,radio.archived_fact,radio.embedding,viewer_derived.coverage_passage"
        )
        db = client.app.app.state.db
        read = db.read

        @asynccontextmanager
        async def brief(*args, **kwargs):
            async with read(*args, **kwargs) as conn:
                await conn.execute("SET LOCAL statement_timeout='3s'")
                # A copy of many millions looks each event up. This one is small enough to merge.
                await conn.execute("SET LOCAL enable_mergejoin=off")
                yield conn

        monkeypatch.setattr(db, "read", brief)
        reply = client.post(BASE + "meaning/query", json={"q": "car", "send": True})
        assert reply.is_success, reply.json()
        found = reply.json()
        assert found["more"] and found["partial"] and len(found["items"]) == 50
        # Each later passage points closer to the vector of the query.
        assert found["items"][0]["passage"] == "Please bring the hkh"
    finally:
        remove(world, busy.name)
        catch_up(world)


def test_coverage_visits_each_edited_event_once(world, browser, monkeypatch):
    """A second event lookup used to repeat the recording stamp scan for every edit."""
    client, _ = browser
    recording = data.Recording("edited", "EX-Receiver-2", NOON, data.PAGER)
    for i in range(1500):
        decoded = {"type": "state"} if i % 5 == 0 else {"text": "Invented message"}
        recording.heard("example", 100 + i, decoded=decoded)
    load(world, recording)
    pg = world.pg
    try:
        catch_up(world)
        db = client.app.app.state.db
        read = db.read
        work = []

        async def visited(conn):
            row = await (await conn.execute(EVENT_READS)).fetchone()
            return row[0]

        @asynccontextmanager
        async def measure(*args, **kwargs):
            async with read(*args, **kwargs) as conn:
                before = await visited(conn)
                yield conn
                work.append(await visited(conn) - before)

        monkeypatch.setattr(db, "read", measure)
        report = lambda: {
            r["field"]: r
            for r in client.get(BASE + "coverage").json()["rows"]
            if r["day"] == "2025-10-27"
        }
        before = report()
        pg.execute("""WITH added AS (
            INSERT INTO viewer.item(key,recording,kind,protocol,freq_hz,t,sample,event,alone)
            SELECT e.event_key,r.uid,e.kind::text,'example',e.freq_hz,e.t,e.sample_start,e.id,true
            FROM radio.event e JOIN radio.recording r ON r.id=e.recording_id WHERE r.radio='EX-Receiver-2'
            RETURNING id)
            INSERT INTO viewer.edit(item,kind,subject,source,value)
            SELECT id,'note','','hand','\"Invented note\"' FROM added""")
        after = report()
        assert after["Note"]["ready"] == 1500
        assert after["Identity"]["possible"] == before["Identity"]["possible"] + 300
        assert after["Identity"]["waiting"] == 300
        assert work[1] - work[0] <= 1500, "coverage reread edited events"
    finally:
        pg.execute("""DELETE FROM viewer.edit d USING viewer.item i,radio.recording r
            WHERE d.item=i.id AND i.recording=r.uid AND r.radio='EX-Receiver-2'""")
        pg.execute("""DELETE FROM viewer.item i USING radio.recording r
            WHERE i.recording=r.uid AND r.radio='EX-Receiver-2'""")
        remove(world, recording.name)
        catch_up(world)


def test_summaries_follow_edits_and_independent_readings(world, browser):
    client, _ = browser
    report = lambda: client.get(BASE + "coverage").json()
    many = frames_for_many()
    for i in range(1200):
        many.heard("example", 100 + i, decoded={"type": "state"})
    load(world, many)
    try:
        catch_up(world)
        key, uid = world.pg.execute(
            "SELECT event_key,r.uid FROM radio.event e JOIN radio.recording r ON r.id=e.recording_id WHERE e.kind='frame' ORDER BY e.t LIMIT 1"
        ).fetchone()
        change(client, "note", "a note", items=[{"key": key, "recording": uid.hex}])
        change(client, "name", "First", subject="dmr-radio::EX-1")
        change(client, "name", "Second", subject="dmr-group::EX-TG1")
        rows = {r["field"]: r for r in report()["rows"] if r["day"] == "2025-10-26"}
        assert rows["Name"]["ready"] == 6 and rows["Note"]["ready"] == 1
        assert rows["Identity"]["waiting"] == 1
        call = world.pg.execute("SELECT event_key FROM radio.event WHERE kind='call'").fetchone()[0]
        transcribe(world, call, "late", "Please open the door")
        on(world, coverage._compare)
        assert report()["loading"]
        catch_up(world)
        late = lambda: next(row for row in report()["rows"] if row["model"] == "late")
        # The transcript revision now schedules search before coverage in this
        # refresh, without waiting for a separate transcript comparison.
        assert late()["waiting"] == 0
        assert late()["ready"] == 1
        on(world, search_items.transcripts)
        on(world, coverage._compare)
        catch_up(world)
        assert late()["ready"] == 1
    finally:
        world.pg.execute("DELETE FROM radio.transcript WHERE model='late'")
        remove(world, many.name)
        on(world, search_items.transcripts)
        on(world, coverage._compare)
        catch_up(world)
