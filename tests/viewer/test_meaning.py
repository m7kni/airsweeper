"""Follow invented text from the viewer to a loopback vector service and back."""

import hashlib
import json
import os
import socket
import sys
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace

import pytest
from psycopg import AsyncServerCursor

from airsweeper import listen_embed
from airsweeper.viewer import embedding, migrate
from airsweeper.viewer.refresh import coverage
from tests.viewer import data
from tests.viewer.data import servers
from tests.viewer.data.embeddings import MODEL, allow, gateway
from tests.viewer.test_edits import World, change
from tests.viewer.test_refresh import catch_up, load, remove
from tests.viewer.test_search import NOON, made_world, transcribe

BASE = "/api/v1/"
MESSAGE = "Please move the vehicle"
SPEECH = "There is smoke on the road"
OPTIONS = {
    "server": True,
    "enabled": True,
    "allowed": ["pocsag", "dmr"],
    "daily": 50,
    "speech": False,
}


@pytest.fixture(scope="module")
def world(tmp_path_factory: pytest.TempPathFactory) -> Iterator[World]:
    if os.getenv("TEST_PARADEDB") != "1":
        pytest.skip("set TEST_PARADEDB=1 with Docker and the search extra")
    folder = tmp_path_factory.mktemp("meaning")
    folder.chmod(0o700)
    # Enough slots for concurrent viewers, a sender and the refresh worker,
    # but not for keeping every previous test's viewer pools alive.
    with (
        servers.paradedb(settings=("-c", "max_connections=16")) as (_, dsn),
        servers.connect(dsn) as pg,
    ):
        made = made_world(folder, pg, dsn)
        recording = data.Recording("example", "EX-Receiver-3", NOON, data.PAGER)
        for i, text in enumerate(
            [
                MESSAGE,
                "Please keep this encrypted",
                "Please hide the position",
                "Please exclude this type",
                "Please omit failed checks",
            ]
        ):
            recording.heard("flex" if i == 3 else "pocsag", i + 1, i != 4, decoded={"text": text})
        recording.add(
            "calls",
            "dmr",
            10,
            slot=1,
            seconds=3,
            status="ok",
            encrypted=False,
            source="EX-1",
            talkgroup="EX-TG7",
            group=True,
        )
        load(made, recording)
        pg.execute(
            """UPDATE radio.event SET encrypted=true WHERE id IN (SELECT event_id FROM radio.document WHERE text LIKE '%encrypted')"""
        )
        pg.execute(
            """INSERT INTO radio.position(event_id,t,geog,format) SELECT event_id,t,ST_GeogFromText('POINT EMPTY'),'example' FROM radio.document WHERE text LIKE '%position'"""
        )
        row = pg.execute("SELECT event_key FROM radio.event WHERE kind='call'").fetchone()
        assert row is not None
        key = row[0]
        transcribe(made, key, "sample", SPEECH)
        catch_up(made)
        try:
            yield made
        finally:
            for client in made.clients:
                client.__exit__(None, None, None)


@contextmanager
def _viewer_gateway(world: World, **options):
    """Share the archive, not the viewer pools, between tests."""
    with gateway(world.folder, **options) as received:
        first = len(world.clients)
        try:
            yield received
        finally:
            # Include second viewers opened for concurrent queries and restarts.
            while len(world.clients) > first:
                world.clients.pop().__exit__(None, None, None)


@pytest.fixture
def browser(world: World):
    allow(world.pg)
    world.pg.execute(
        "TRUNCATE radio.embedding,radio.embedding_model,radio.embedding_send,radio.budget"
    )
    world.pg.execute(
        "UPDATE radio.embedding_control SET enabled=DEFAULT,daily=DEFAULT,speech=DEFAULT,allowed=DEFAULT"
    )
    with _viewer_gateway(world) as received:
        world.settings = replace(
            world.settings, embedding=json.loads((world.folder / "embedding.json").read_bytes())
        )
        yield world.browser(), received


@pytest.mark.parametrize("dimensions", [512, 1024])
def test_local_meaning(world, dimensions, monkeypatch):
    pg = world.pg
    allow(pg)
    pg.execute("TRUNCATE radio.embedding,radio.embedding_model,radio.embedding_send,radio.budget")
    pg.execute("INSERT INTO radio.budget VALUES(current_date-1,1,10)")
    pg.execute("UPDATE radio.embedding_control SET enabled=false")
    with _viewer_gateway(
        world, model="example/local", dimensions=dimensions, price="0"
    ) as received:
        server = json.loads((world.folder / "embedding.json").read_bytes())
        monkeypatch.setattr(world, "settings", replace(world.settings, embedding=server))
        client = world.browser()
        connect = socket.socket.connect

        def local(sock, address):
            if sock.family in (socket.AF_INET, socket.AF_INET6):
                assert address[0] in ("127.0.0.1", "::1")
            return connect(sock, address)

        monkeypatch.setattr(socket.socket, "connect", local)
        monkeypatch.setitem(sys.modules, "tiktoken", None)
        assert client.post(BASE + "meaning/settings", json=OPTIONS).is_success
        catch_up(world)
        report = client.get(BASE + "coverage").json()
        assert report["model"] == "example/local" and report["dimensions"] == dimensions
        assert report["price"] == report["left"] == 0
        local_texts = [MESSAGE, "Please hide the position"]
        assert report["preview"]["tokens"] == sum(map(len, local_texts)) and not received
        quote = report["preview"]["quote"]
        assert client.post(BASE + "meaning/index", json={"quote": quote}).json() == {"indexed": 2}
        query = BASE + "meaning/query"
        assert client.post(query, json={"q": "car"}).json()["tokens"] == 3
        for send in (True, False):
            result = client.post(query, json={"q": "car", "send": send}).json()
            assert [item["passage"] for item in result["items"]] == [MESSAGE]
        assert sorted(received[:-1]) == sorted(local_texts) and received[-1] == "car"
        assert pg.execute(
            "SELECT sum(dollars),sum(tokens) FROM radio.embedding_send"
        ).fetchone() == (0, sum(map(len, local_texts)) + 3)
        rows, waiting, _ = world.run(lambda conn: embedding.summary(conn, report))
        assert not waiting and rows[0]["model"] == "example/local" and rows[0]["ready"] == 2
        other = report | {"model": "another"}
        rows, waiting, _ = world.run(lambda conn: embedding.summary(conn, other))
        assert len(waiting) == 2 and rows[0]["ready"] == 0


def test_local_same_time_waiting_continuation_visits_every_passage(world, monkeypatch):
    """201 waiting passages at one timestamp page without overlap or a skipped event."""
    pg = world.pg
    allow(pg)
    pg.execute("TRUNCATE radio.embedding,radio.embedding_model,radio.embedding_send,radio.budget")
    pg.execute(
        """UPDATE radio.embedding_control SET enabled=DEFAULT,daily=DEFAULT,
        speech=DEFAULT,allowed=DEFAULT"""
    )
    short = "Please move the vehicle"
    long_texts = [f"Please move the vehicle to gate {i:03d}" for i in range(1, 202)]
    made = data.Recording("same-time-waiting", "EX-Receiver-7", NOON, data.PAGER)
    for i, text in enumerate(long_texts):
        made.heard("dmr", 10, event_index=i, decoded={"text": text})
    for i in range(1001):
        made.heard("example", 10, event_index=i, decoded={"type": "state", "sequence": i})
    load(world, made)
    try:
        # Make the earliest event id the only passage that fits the daily allowance.
        (first_event,) = pg.execute(
            """SELECT e.id FROM radio.event e JOIN radio.recording r ON r.id=e.recording_id
            JOIN radio.document d ON d.event_id=e.id
            WHERE r.radio=%s AND e.kind='message' ORDER BY e.id LIMIT 1""",
            (made.receiver,),
        ).fetchone()
        pg.execute(
            """UPDATE radio.document SET text=%s,
            text_hash=substr(encode(sha256(convert_to(%s,'UTF8')),'hex'),1,32)::uuid
            WHERE event_id=%s AND part='message'""",
            (short, short, first_event),
        )
        catch_up(world)
        texts = [
            text
            for (text,) in pg.execute(
                """SELECT d.text FROM radio.event e JOIN radio.recording r ON r.id=e.recording_id
                JOIN radio.document d ON d.event_id=e.id
                WHERE r.radio=%s AND e.kind='message' ORDER BY e.id""",
                (made.receiver,),
            )
        ]
        assert len(texts) == 201 and texts[0] == short
        with _viewer_gateway(
            world, model="example/local:small", dimensions=512, price="0"
        ) as received:
            server = json.loads((world.folder / "embedding.json").read_bytes())
            monkeypatch.setattr(world, "settings", replace(world.settings, embedding=server))
            client = world.browser()
            options = {
                "server": True,
                "enabled": True,
                "allowed": ["dmr"],
                "daily": len(short.encode()),
                "speech": False,
            }
            assert client.post(BASE + "meaning/settings", json=options).is_success
            report = client.get(BASE + "coverage").json()
            expected = {hashlib.sha256(text.encode()).digest() for text in texts}
            _, first, after = world.run(lambda conn: embedding.summary(conn, report))
            assert after is not None and len(first) == 200
            _, second, following = world.run(lambda conn: embedding.summary(conn, report, after))
            assert following is None
            assert first.keys().isdisjoint(second), "continuation repeated scanned passages"
            assert set(first) | set(second) == expected
            assert first[hashlib.sha256(short.encode()).digest()] == first_event
            assert report["preview"]["count"] == 1
            assert report["preview"]["tokens"] == len(short.encode())
            quote = report["preview"]["quote"]
            assert client.post(BASE + "meaning/index", json={"quote": quote}).json() == {
                "indexed": 1
            }
            assert received == [short]
            assert client.post(BASE + "meaning/settings", json=options | {"daily": 1000}).is_success
            result = client.post(BASE + "meaning/query", json={"q": "vehicle", "send": True}).json()
            assert [item["passage"] for item in result["items"]] == [short]
            assert received == [short, "vehicle"]
    finally:
        remove(world, made.name)
        catch_up(world)
        pg.execute(
            "TRUNCATE radio.embedding,radio.embedding_model,radio.embedding_send,radio.budget"
        )
        pg.execute(
            """UPDATE radio.embedding_control SET enabled=DEFAULT,daily=DEFAULT,
            speech=DEFAULT,allowed=DEFAULT"""
        )


def test_local_waiting_continuation_keeps_older_copy_after_new_arrival(world, monkeypatch):
    """A newer hearing of the final waiting passage cannot hide its older eligible copy."""
    pg = world.pg
    allow(pg)
    pg.execute("TRUNCATE radio.embedding,radio.embedding_model,radio.embedding_send,radio.budget")
    pg.execute(
        """UPDATE radio.embedding_control SET enabled=DEFAULT,daily=DEFAULT,
        speech=DEFAULT,allowed=DEFAULT"""
    )
    short = "Please move the vehicle"
    long_texts = [f"Please move the vehicle to gate {i:03d}" for i in range(1, 201)]
    made = data.Recording("waiting-copy", "EX-Receiver-7", NOON, data.PAGER)
    for i, text in enumerate(long_texts):
        made.heard("dmr", 20, event_index=i, decoded={"text": text})
    made.heard("dmr", 10, decoded={"text": short})
    for i in range(1001):
        made.heard("example", 10, event_index=i, decoded={"type": "state", "sequence": i})
    newer = data.Recording("newer-copy", "EX-Receiver-8", NOON, data.PAGER)
    newer.heard("dmr", 30, decoded={"text": short})
    load(world, made)
    try:
        catch_up(world)
        with _viewer_gateway(
            world, model="example/local:waiting-copy", dimensions=512, price="0"
        ) as received:
            server = json.loads((world.folder / "embedding.json").read_bytes())
            monkeypatch.setattr(world, "settings", replace(world.settings, embedding=server))
            client = world.browser()
            options = {
                "server": True,
                "enabled": True,
                "allowed": ["dmr"],
                "daily": len(short.encode()),
                "speech": False,
            }
            assert client.post(BASE + "meaning/settings", json=options).is_success
            first = client.get(BASE + "coverage").json()["preview"]
            assert first["count"] == 0 and first["after"]
            load(world, newer)
            catch_up(world)
            second = client.get(BASE + "coverage", params={"after": first["after"]}).json()
            assert second["preview"]["count"] == 1, "newer copy hid the older eligible passage"
            assert second["preview"]["tokens"] == len(short.encode())
            assert client.post(
                BASE + "meaning/index", json={"quote": second["preview"]["quote"]}
            ).json() == {"indexed": 1}
            assert received == [short]
    finally:
        remove(world, newer.name)
        remove(world, made.name)
        catch_up(world)
        pg.execute(
            "TRUNCATE radio.embedding,radio.embedding_model,radio.embedding_send,radio.budget"
        )
        pg.execute(
            """UPDATE radio.embedding_control SET enabled=DEFAULT,daily=DEFAULT,
            speech=DEFAULT,allowed=DEFAULT"""
        )


def test_local_search_filters_before_collecting_passages(world, monkeypatch):
    """A narrow local search reads only its own candidate passages before ranking."""
    pg = world.pg
    allow(pg)
    pg.execute("TRUNCATE radio.embedding,radio.embedding_model,radio.embedding_send,radio.budget")
    pg.execute(
        """UPDATE radio.embedding_control SET enabled=DEFAULT,daily=DEFAULT,
        speech=DEFAULT,allowed=DEFAULT"""
    )
    made = data.Recording("local-filter", "EX-Receiver-9", NOON, data.PAGER)
    for i in range(1001):
        made.heard("example", i + 100, decoded={"type": "state"})
    matching = [f"Please move the vehicle to gate {i:03d}" for i in range(55)]
    excluded = [f"Please move the vehicle elsewhere {i:03d}" for i in range(20)]
    for i, text in enumerate(matching):
        made.heard("pocsag", 10 + i, channel=1, decoded={"text": text})
    for i, text in enumerate(excluded):
        made.heard("pocsag", 200 + i, channel=0, decoded={"text": text})
    load(world, made)
    try:
        catch_up(world)
        with _viewer_gateway(
            world, model="example/local:filter", dimensions=512, price="0"
        ) as received:
            server = json.loads((world.folder / "embedding.json").read_bytes())
            monkeypatch.setattr(world, "settings", replace(world.settings, embedding=server))
            client = world.browser()
            options = {
                "server": True,
                "enabled": True,
                "allowed": ["pocsag"],
                "daily": 100000,
                "speech": False,
            }
            assert client.post(BASE + "meaning/settings", json=options).is_success
            quote = client.get(BASE + "coverage").json()["preview"]["quote"]
            indexed = client.post(BASE + "meaning/index", json={"quote": quote}).json()
            assert indexed["indexed"] >= len(matching) + len(excluded)
            allowed_ids = {
                row[0]
                for row in pg.execute(
                    """SELECT e.id FROM radio.event e JOIN radio.recording r
                    ON r.id=e.recording_id WHERE r.radio=%s AND e.freq_hz=%s""",
                    (made.receiver, data.PAGER + 12_500),
                )
            }
            seen: list[int] = []
            safe = embedding.sender.safe

            def observe(row, local=False):
                seen.append(row["id"])
                return safe(row, local=local)

            monkeypatch.setattr(embedding.sender, "safe", observe)
            asked = {
                "q": "vehicle",
                "send": True,
                "filter": {"frequencies": [{"hz": data.PAGER + 12_500}]},
            }
            first = client.post(BASE + "meaning/query", json=asked)
            assert first.is_success, first.json()
            page = first.json()
            assert [item["passage"] for item in page["items"]] == matching[::-1][:50]
            assert page["more"] and page["after"]
            assert set(seen) == allowed_ids, "local search checked passages outside the filter"
            seen.clear()
            second = client.post(
                BASE + "meaning/query",
                json={"q": "vehicle", "filter": asked["filter"], "after": page["after"]},
            )
            assert second.is_success, second.json()
            rest = second.json()
            assert [item["passage"] for item in rest["items"]] == matching[::-1][50:]
            assert not rest["more"] and rest["after"] is None
            assert set(seen) <= allowed_ids
            assert received.count("vehicle") == 1
    finally:
        remove(world, made.name)
        catch_up(world)
        pg.execute(
            "TRUNCATE radio.embedding,radio.embedding_model,radio.embedding_send,radio.budget"
        )
        pg.execute(
            """UPDATE radio.embedding_control SET enabled=DEFAULT,daily=DEFAULT,
            speech=DEFAULT,allowed=DEFAULT"""
        )


def test_radio_queries_and_voice_protocols(browser):
    client, received = browser
    protocols = [
        "airband-am",
        "military-am",
        "am",
        "nfm",
        "amateur-fm",
        "repeater-fm",
        "marine-fm",
        "business-fm",
        "short-fm",
        "usb",
        "lsb",
        "broadcast-fm",
        "dmr",
        "dpmr",
        "nxdn48",
        "nxdn96",
        "p25",
        "p25p2",
        "fusion",
        "dstar",
        "m17",
        "x2",
        "pocsag",
        "flex",
    ]
    options = OPTIONS | {"speech": True, "allowed": protocols, "daily": 200}
    assert client.post(BASE + "meaning/settings", json=options).is_success
    report = client.get(BASE + "coverage").json()
    assert set(protocols) == set(report["types"]) == set(report["allowed"])
    path = BASE + "meaning/query"
    words = ["channel 16", "FL350", "10-4", "l'été", "d\u2019été", "航空"]
    for query in words:
        reply = client.post(path, json={"q": query + " type:am", "send": True})
        assert reply.is_success and not reply.json()["items"], reply.json()
    assert not client.post(path, json={"q": "example.org", "send": True}).is_success
    assert received == words


def test_preview_and_consent(browser):
    client, received = browser
    post = lambda path, **data: client.post(BASE + "meaning/" + path, json=data)
    report = lambda: client.get(BASE + "coverage").json()
    assert not report()["enabled"]
    assert post("query", q="car", send=True).status_code == 409
    assert post("index", quote=report()["preview"]["quote"]).status_code == 409
    assert post("settings", **(OPTIONS | {"server": False})).status_code == 409
    assert post("settings", **OPTIONS).is_success
    cost = report()["preview"]
    assert cost["words"] == 4 and cost["count"] == 1
    assert post("query", q="car kind:message").json()["query"] == "car"
    assert not received
    assert post("index", quote=cost["quote"]).json() == {"indexed": 1}
    assert received == [MESSAGE]
    reply = post("query", q="car kind:message", send=True).json()
    assert [r["passage"] for r in reply["items"]] == [MESSAGE]
    assert received == [MESSAGE, "car"]
    assert not post("query", q="car", filter={"kinds": ["call"]}, send=True).json()["items"]
    assert post("settings", **(OPTIONS | {"speech": True})).is_success
    cost = report()["preview"]
    assert cost["words"] == cost["tokens"] == 6
    assert post("query", q="car").json()["partial"]
    assert received == [MESSAGE, "car"]
    assert post("index", quote=cost["quote"]).is_success
    assert received == [MESSAGE, "car", SPEECH]
    answer = post("query", q="fire", send=True).json()
    assert answer["items"][0]["passage"] == SPEECH and not answer["partial"]
    assert post("settings", **OPTIONS).is_success
    assert not post("query", q="fire", send=True).json()["items"]
    assert report()["spent"] == 12  # ten indexed tokens and two distinct queries
    row = next(r for r in report()["rows"] if r["field"] == "Transcript")
    assert row["day"] == "2025-10-27" and row["possible"] == row["ready"] == 1 and row["updated"]

    model = next(r for r in report()["rows"] if r["field"] == "Speech")
    assert model["model"] == "sample" and model["ready"] == model["possible"] == 1


def test_speech_waiting_for_audio_or_index(world, browser):
    client, _ = browser
    calls = data.Recording("speech-queue", "EX-Receiver-4", NOON, data.PAGER)
    for second, status in [(20, "failed"), (30, "ok")]:
        calls.add("calls", "dmr", second, status=status, seconds=3, file=f"example-{second}.mp3")
    load(world, calls)
    pg = world.pg
    pg.execute("""INSERT INTO radio.transcript_model(model,version,settings,run_started,source)
        VALUES('queued','1','{}',now(),'example')""")

    def queue():
        rows = client.get(BASE + "coverage").json()["rows"]
        return next(r for r in rows if r["model"] == "queued")

    try:
        states = pg.execute("""SELECT t.state,t.reason,t.event_key FROM radio.call_transcript t
            JOIN radio.event e ON e.id=t.event_id WHERE t.model='queued' ORDER BY e.t""").fetchall()
        assert [(state, reason) for state, reason, _ in states] == [
            ("not allowed", "no audio"),
            ("not allowed", "bad audio"),
            ("waiting", None),
        ]
        row = queue()
        assert row["waiting"] == 1
        assert row["possible"] == 1 and row["failed"] == 0
        # A reading already made still counts without its audio. Until the search
        # worker catches up it is waiting for indexing, not for transcription.
        transcribe(world, states[0][2], "queued", "a second reading")
        row = queue()
        assert row["possible"] == row["waiting"] == 2 and row["ready"] == 0
    finally:
        pg.execute("DELETE FROM radio.transcript WHERE model='queued'")
        pg.execute("DELETE FROM radio.transcript_model WHERE model='queued'")
        remove(world, calls.name)


def test_encrypted_and_excluded_cannot_be_requested(world, browser):
    client, received = browser
    assert client.post(BASE + "meaning/settings", json=OPTIONS).is_success
    quote = client.get(BASE + "coverage").json()["preview"]["quote"]
    # The source changed after the owner saw the estimate. Even a previously valid
    # quote must not send the passage, though the search row still has its text.
    change = "UPDATE radio.event SET encrypted=%s WHERE id IN (SELECT event_id FROM radio.document WHERE text=%s)"
    world.pg.execute(change, (True, MESSAGE))
    try:
        assert client.post(BASE + "meaning/index", json={"quote": quote}).status_code == 409
        assert client.get(BASE + "coverage").json()["spent"] == 0 and not received
    finally:
        world.pg.execute(change, (False, MESSAGE))
    assert client.post(BASE + "meaning/settings", json=OPTIONS | {"allowed": []}).is_success
    preview = client.get(BASE + "coverage").json()["preview"]
    assert preview["count"] == 0
    response = client.post(
        BASE + "meaning/index",
        json={"quote": preview["quote"], "text": "Please keep this encrypted"},
    )
    assert response.status_code == 409 and not received


@pytest.mark.parametrize("marker", ['{"protected":true}', '{"decoded":{"protected":true}}'])
def test_current_passage_eligibility(world, browser, marker):
    client, received = browser
    assert client.post(BASE + "meaning/settings", json=OPTIONS | {"speech": True}).is_success
    report = lambda: client.get(BASE + "coverage").json()
    ready = lambda: client.get(BASE + "coverage/gaps").json()["ready"]
    before = report()
    indexed = ready()
    pg = world.pg
    event, fields = pg.execute(
        """SELECT e.id,e.fields::text FROM radio.event e JOIN radio.document d
        ON d.event_id=e.id WHERE d.text=%s""",
        (MESSAGE,),
    ).fetchone()

    def set_source(changed):
        with pg.transaction():
            pg.execute(
                "UPDATE radio.event SET fields=%s::jsonb WHERE id=%s",
                (marker if changed else fields, event),
            )
            pg.execute("UPDATE radio.call SET status=%s", ("encrypted audio" if changed else "ok",))

    def index():
        return client.post(BASE + "meaning/index", json={"quote": before["preview"]["quote"]})

    try:
        set_source(True)
        assert index().status_code == 409
        current = report()
        assert not received and current["spent"] == current["preview"]["words"] == 0
        assert ready() == indexed - 2
        assert not any(r["field"] in ("Speech", "Transcript") for r in current["rows"])
        messages = lambda data: next(r["ready"] for r in data["rows"] if r["field"] == "Message")
        assert messages(current) == messages(before) - 1
        set_source(False)
        assert index().json() == {"indexed": 2}
        assert received == [SPEECH, MESSAGE]
        set_source(True)
        assert not report()["preview"]["rows"]
        query = {"q": "fire car"}
        assert client.post(BASE + "meaning/query", json=query).json()["words"] == 2
        assert received == [SPEECH, MESSAGE] and report()["spent"] == 10
        result = client.post(BASE + "meaning/query", json=query | {"send": True}).json()
        assert not result["items"] and received == [SPEECH, MESSAGE, "fire car"]
        assert report()["spent"] == 12
    finally:
        set_source(False)


def test_concurrent_queries(world, browser):
    client, received = browser
    assert client.post(BASE + "meaning/settings", json=OPTIONS | {"daily": 1}).is_success
    other = world.browser()
    with ThreadPoolExecutor(2) as pool:
        codes = list(
            pool.map(
                lambda c, q: (
                    c.post(BASE + "meaning/query", json={"q": q, "send": True}).status_code
                ),
                [client, other],
                ["car", "fire"],
            )
        )
    assert sorted(codes) == [200, 409] and received == [["car", "fire"][codes.index(200)]]


def test_query_retry_after_rejection(world, browser):
    client, received = browser
    assert client.post(BASE + "meaning/settings", json=OPTIONS | {"daily": 2}).is_success
    query = {"q": "car", "send": True}
    path = BASE + "meaning/query"
    received.fail = True
    assert client.post(path, json=query).status_code == 503
    received.fail = False
    other = world.browser()
    assert other.post(path, json={"q": "car"}).is_success
    assert received == ["car"]
    assert client.get(BASE + "coverage").json()["spent"] == 1

    with ThreadPoolExecutor(2) as pool:
        codes = sorted(pool.map(lambda c: c.post(path, json=query).status_code, [client, other]))
    # The second caller either sees a pending reservation or reuses the vector.
    assert codes in ([200, 409], [200, 200])
    assert client.post(path, json=query).is_success
    assert other.post(path, json={"q": "fire", "send": True}).status_code == 409
    assert received == ["car", "car"]
    assert client.get(BASE + "coverage").json()["spent"] == 2


def test_query_retry_stops_after_uncertain_send(world, browser, monkeypatch):
    client, received = browser
    assert client.post(BASE + "meaning/settings", json=OPTIONS).is_success
    query = {"q": "car", "send": True}
    path = BASE + "meaning/query"
    received.fail = True
    assert client.post(path, json=query).status_code == 503
    assert client.post(path, json=query).status_code == 503
    assert received == ["car", "car"]
    received.fail = False

    def lost_reply(settings, texts):
        raise TimeoutError

    with monkeypatch.context() as patch:
        patch.setattr(listen_embed, "request", lost_reply)
        assert client.post(path, json=query).status_code == 503
    assert world.browser().post(path, json=query).status_code == 409
    assert received == ["car", "car"]
    assert client.get(BASE + "coverage").json()["spent"] == 3


def test_interruption_and_outage(world, browser, monkeypatch):
    client, received = browser
    assert client.post(BASE + "meaning/settings", json=OPTIONS | {"daily": 5}).is_success
    received.fail = True
    preview = client.get(BASE + "coverage").json()["preview"]
    assert client.post(BASE + "meaning/index", json={"quote": preview["quote"]}).status_code == 503
    report = client.get(BASE + "coverage").json()
    assert report["spent"] == 4 and report["preview"]["rows"][0]["failed"] == 1

    def crash(settings, texts):
        raise RuntimeError("interrupted")

    monkeypatch.setattr(listen_embed, "request", crash)
    query = {"q": "car", "send": True}
    with pytest.raises(RuntimeError, match="interrupted"):
        client.post(BASE + "meaning/query", json=query)
    restarted = world.browser()
    assert restarted.post(BASE + "meaning/query", json=query).status_code == 409
    for mode, q in [("exact", "vehicle"), ("fuzzy", "vehicel")]:
        assert restarted.get(BASE + "search", params={"q": q, "mode": mode}).json()["items"]


def recount(world):
    """Simulate upgrading a copy with existing coverage stamps."""
    world.pg.execute("DELETE FROM viewer_derived.migration WHERE name='0062_speech-eligibility'")
    migrate.migrate(world.settings)
    catch_up(world)


def test_completed_coverage_rechecks_eligible_passages_once(world, browser, monkeypatch):
    client, received = browser
    pg = world.pg
    archive = data.Recording("older-coverage", "EX-Receiver-2", NOON, data.PAGER)
    for i in range(1001):
        archive.heard("example", i + 100, decoded={"type": "state"})
    archive.add("calls", "am", 10, seconds=2, status="audio", encrypted=None)
    load(world, archive)
    try:
        key = pg.execute("""SELECT e.event_key FROM radio.event e JOIN radio.protocol p
            ON e.protocol_id=p.id WHERE p.name='am' AND e.kind='call'""").fetchone()[0]
        text = "Please move the vehicle on CH16"
        transcribe(world, key, "invented", text)
        # The old worker completed text-coverage, but omitted AM and had no
        # separate versioned stamp for the passage keys.
        with monkeypatch.context() as old:
            old.setattr(embedding, "TYPES", ("pocsag", "flex", "dmr"))
            catch_up(world)
        pg.execute("DELETE FROM viewer_derived.loaded WHERE step=%s", (coverage.PASSAGES,))
        projection = "SELECT xmin::text FROM viewer_derived.coverage_passage WHERE protocol='am'"
        assert not pg.execute(projection).fetchall()
        assert (
            pg.execute("""SELECT count(*) FROM viewer_derived.loaded
            WHERE step='text-coverage' AND stamp IS NOT NULL""").fetchone()[0]
            >= 2
        )
        options = OPTIONS | {"allowed": ["am"], "speech": True}
        assert client.post(BASE + "meaning/settings", json=options).is_success
        catch_up(world)
        report = client.get(BASE + "coverage").json()
        assert report["recordings"] == report["counted"] and not report["loading"]
        assert report["preview"]["count"] == 1
        written = pg.execute(projection).fetchall()
        assert len(written) == 1 and not received
        catch_up(world)
        assert pg.execute(projection).fetchall() == written
        quote = report["preview"]["quote"]
        assert client.post(BASE + "meaning/index", json={"quote": quote}).json() == {"indexed": 1}
        reply = client.post(BASE + "meaning/query", json={"q": "car", "send": True}).json()
        assert [item["passage"] for item in reply["items"]] == [text]
        assert received == [text, "car"]
    finally:
        pg.execute("DELETE FROM radio.transcript WHERE model='invented'")
        remove(world, archive.name)
        catch_up(world)


def test_upgraded_passage_projection_revisits_widened_eligibility(world, browser):
    client, received = browser
    pg = world.pg
    archive = data.Recording("widened-eligibility", "EX-Receiver-9", NOON, data.PAGER)
    for i in range(1001):
        archive.heard("example", i + 100, decoded={"type": "state"})
    archive.add("calls", "nxdn48", 10, seconds=3, status="audio", encrypted=None)
    load(world, archive)
    try:
        key = pg.execute(
            """SELECT e.event_key FROM radio.event e JOIN radio.protocol p
            ON e.protocol_id=p.id JOIN radio.recording r ON r.id=e.recording_id
            WHERE r.radio=%s AND p.name='nxdn48' AND e.kind='call'""",
            (archive.receiver,),
        ).fetchone()[0]
        text = "Go to 3"
        transcribe(world, key, "invented", text)
        catch_up(world)
        # A copy that already finished the v2 passage projection under the old
        # eligibility keeps its current recording stamp while missing this key.
        (stamp,) = pg.execute(
            """SELECT l.stamp FROM viewer_derived.loaded l JOIN radio.recording r
            ON r.uid=l.recording WHERE r.radio=%s AND l.step='text-coverage'""",
            (archive.receiver,),
        ).fetchone()
        pg.execute(
            """DELETE FROM viewer_derived.loaded l USING radio.recording r
            WHERE l.recording=r.uid AND r.radio=%s AND l.step LIKE 'meaning-passages-%%'
            AND l.step<>'meaning-passages-v2'""",
            (archive.receiver,),
        )
        pg.execute(
            """INSERT INTO viewer_derived.loaded(step,recording,stamp)
            SELECT 'meaning-passages-v2',r.uid,%s FROM radio.recording r WHERE r.radio=%s
            ON CONFLICT(step,recording) DO UPDATE
            SET stamp=excluded.stamp,failed=NULL,retry=NULL""",
            (stamp, archive.receiver),
        )
        pg.execute(
            """DELETE FROM viewer_derived.coverage_passage p USING radio.recording r
            WHERE p.recording=r.uid AND r.radio=%s AND p.field='Transcript'""",
            (archive.receiver,),
        )
        assert not pg.execute(
            """SELECT FROM viewer_derived.coverage_passage p JOIN radio.recording r
            ON r.uid=p.recording WHERE r.radio=%s AND p.field='Transcript'""",
            (archive.receiver,),
        ).fetchall()
        assert (
            pg.execute(
                """SELECT count(*) FROM viewer_derived.loaded l JOIN radio.recording r
                ON r.uid=l.recording WHERE r.radio=%s AND l.step='meaning-passages-v2'
                AND l.stamp IS NOT NULL""",
                (archive.receiver,),
            ).fetchone()[0]
            == 1
        )
        # The ordinary worker upgrade revisits unchanged recordings when the
        # passage projection version changes.
        catch_up(world)
        assert (
            pg.execute(
                """SELECT count(*) FROM viewer_derived.coverage_passage p
            JOIN radio.recording r ON r.uid=p.recording
            WHERE r.radio=%s AND p.field='Transcript'""",
                (archive.receiver,),
            ).fetchone()[0]
            == 1
        )
        options = OPTIONS | {"speech": True, "allowed": ["nxdn48"]}
        assert client.post(BASE + "meaning/settings", json=options).is_success
        report = client.get(BASE + "coverage").json()
        assert report["summary"] and not report["loading"]
        assert report["preview"]["count"] == 1
        quote = report["preview"]["quote"]
        assert client.post(BASE + "meaning/index", json={"quote": quote}).json() == {"indexed": 1}
        reply = client.post(BASE + "meaning/query", json={"q": "fire", "send": True}).json()
        assert [item["passage"] for item in reply["items"]] == [text]
        assert received == [text, "fire"]
    finally:
        pg.execute("DELETE FROM radio.transcript WHERE model='invented'")
        remove(world, archive.name)
        catch_up(world)


def test_short_call_never_sent(world, browser):
    client, received = browser
    pg = world.pg
    settings = OPTIONS | {"speech": True, "allowed": ["dmr"]}
    assert client.post(BASE + "meaning/settings", json=settings).is_success
    preview = lambda: client.get(BASE + "coverage").json()["preview"]
    quote = preview()["quote"]
    try:
        for seconds in (0.059, 0.060):
            pg.execute("UPDATE radio.call SET audio_seconds=%s", (seconds,))
            assert preview()["count"] == 0
            assert client.post(BASE + "meaning/index", json={"quote": quote}).status_code == 409
            assert not received
        pg.execute("UPDATE radio.call SET audio_seconds=0.061")
        assert client.post(BASE + "meaning/index", json={"quote": quote}).is_success
        assert received == [SPEECH]
    finally:
        pg.execute("UPDATE radio.call SET audio_seconds=NULL")


def test_numbered_reading_and_unknown_call(world, browser):
    client, received = browser
    pg = world.pg
    key, fields = pg.execute(
        "SELECT event_key,fields::text FROM radio.event WHERE kind='call'"
    ).fetchone()
    transcribe(world, key, "short", "Go to 3")
    transcribe(world, key, "copy", "Go to 3")
    transcribe(world, key, "noise", "Radio check. " * 8)
    transcribe(world, key, "link", "Try the link at example.org now")
    try:
        assert client.post(
            BASE + "meaning/settings", json=OPTIONS | {"speech": True, "allowed": ["dmr"]}
        ).is_success
        recount(world)
        assert pg.execute("""SELECT sum(items) FROM viewer_derived.coverage_passage
            WHERE field='Transcript'""").fetchone() == (3,)
        quote = client.get(BASE + "coverage").json()["preview"]
        assert quote["count"] == 2 and quote["rows"][0]["possible"] == 3
        index = lambda: client.post(BASE + "meaning/index", json={"quote": quote["quote"]})
        pg.execute("UPDATE radio.call SET status='unknown'")
        assert index().status_code == 409
        pg.execute("UPDATE radio.call SET status='audio'")
        pg.execute(
            """UPDATE radio.event SET fields=fields || '{"encrypted":null}' WHERE kind='call'"""
        )
        assert index().json() == {"indexed": 2}
        assert sorted(received) == ["Go to 3", SPEECH]
        result = client.post(BASE + "meaning/query", json={"q": "fire", "send": True}).json()
        numbered = next(item for item in result["items"] if item["passage"] == "Go to 3")
        assert numbered["count"] == 1
        assert [row["key"] for row in numbered["hearings"]] == [key]
    finally:
        pg.execute("DELETE FROM radio.transcript WHERE model IN ('short','copy','noise','link')")
        pg.execute("UPDATE radio.event SET fields=%s WHERE kind='call'", (fields,))
        pg.execute("UPDATE radio.call SET status='ok'")


@pytest.mark.parametrize("marker", ['{"encrypted":null}', '{"facts":{"protected":true}}'])
def test_clear_copy_survives_deduplication(world, browser, marker):
    """An older ineligible call cannot hide a clear copy, including short numbered speech."""
    from airsweeper import cli

    client, received = browser
    pg = world.pg
    old, fields, original = pg.execute(
        "SELECT id,fields::text,event_key FROM radio.event WHERE kind='call'"
    ).fetchone()
    extra = data.Recording("duplicate", "EX-Receiver-5", NOON, data.PAGER)
    extra.add("calls", "airband-am", 20, seconds=2, status="audio", encrypted=None)
    load(world, extra)
    key = pg.execute(
        "SELECT event_key FROM radio.event WHERE kind='call' AND id>%s", (old,)
    ).fetchone()[0]
    try:
        pg.execute("UPDATE radio.event SET fields=fields || %s::jsonb WHERE id=%s", (marker, old))
        transcribe(world, key, "overlap", SPEECH)
        for event in (original, key):
            transcribe(world, event, "numbered", "Go to 3")
        options = OPTIONS | {"speech": True, "allowed": ["dmr", "airband-am"]}
        assert client.post(BASE + "meaning/settings", json=options).is_success
        dsn, settings = str(world.folder / "edit.dsn"), str(world.folder / "embedding.json")
        args = ["listen", "embed", "--dsn-file", dsn, "--settings", settings, "--execute"]
        assert cli.main(args) == 0
        assert sorted(received) == ["Go to 3", SPEECH]
    finally:
        pg.execute("UPDATE radio.event SET fields=%s WHERE id=%s", (fields, old))
        pg.execute("DELETE FROM radio.transcript WHERE model IN ('overlap','numbered')")
        remove(world, extra.name)


def test_unknown_privacy_and_numbered_message(world, browser):
    """A protected call stops an earlier quote for legible speech and a clear page."""
    client, received = browser
    pg = world.pg
    old, fields = pg.execute("SELECT id,fields::text FROM radio.event WHERE kind='call'").fetchone()
    text = "Please send 2 crews to gate 12"
    extra = data.Recording("sentences", "EX-Receiver-6", NOON, data.PAGER)
    extra.heard("pocsag", 1, True, decoded={"text": text})
    extra.heard("pocsag", 2, True, decoded={"text": text + " test page"})
    load(world, extra)
    try:
        pg.execute("UPDATE radio.event SET fields=fields - 'encrypted' WHERE id=%s", (old,))
        catch_up(world)
        # A recording containing only pages must also be revisited on upgrade.
        pg.execute("DELETE FROM viewer_derived.coverage_passage WHERE field='Message'")
        recount(world)
        assert client.post(
            BASE + "meaning/settings", json=OPTIONS | {"speech": True, "allowed": ["dmr", "pocsag"]}
        ).is_success
        quote = client.get(BASE + "coverage").json()["preview"]
        assert quote["count"] == 3 and not received
        index = lambda: client.post(BASE + "meaning/index", json={"quote": quote["quote"]})
        pg.execute(
            """UPDATE radio.event SET fields=fields || '{"facts":{"protected":true}}'
            WHERE id=%s""",
            (old,),
        )
        assert index().status_code == 409 and not received
        pg.execute("UPDATE radio.event SET fields=fields - 'facts' WHERE id=%s", (old,))
        assert index().json() == {"indexed": 3}
        assert sorted(received) == [MESSAGE, text, SPEECH]
    finally:
        pg.execute("UPDATE radio.event SET fields=%s WHERE id=%s", (fields, old))
        remove(world, extra.name)
        catch_up(world)


@pytest.mark.parametrize("summarised", [False, True])
def test_repeated_text_across_channels(world, browser, summarised):
    client, received = browser
    extra = data.Recording("repeated", "EX-Receiver-2", NOON, data.PAGER)
    if summarised:
        for i in range(1001):
            extra.heard("example", i + 100, decoded={"type": "state"})
    for second, channel in [(20, 1), (30, 0), (40, 2)]:
        extra.heard("pocsag", second, channel=channel, decoded={"text": MESSAGE})
    load(world, extra)
    try:
        catch_up(world)
        assert client.post(BASE + "meaning/settings", json=OPTIONS).is_success
        quote = client.get(BASE + "coverage").json()["preview"]["quote"]
        assert client.post(BASE + "meaning/index", json={"quote": quote}).is_success

        def search(**filters):
            reply = client.post(
                BASE + "meaning/query", json={"q": "car", "send": True, "filter": filters}
            )
            assert reply.is_success, reply.json()
            items = reply.json()["items"]
            assert [item["passage"] for item in items] == [MESSAGE]
            return items[0]

        assert search()["count"] == 4
        world.pg.execute("UPDATE radio.event SET encrypted=true WHERE freq_hz=150025000")
        result = search(**{"from": "2025-10-27T12:00:10Z", "types": ["pocsag"]})
        assert result["count"] == 2
        assert result["channels"] == [150000000, 150012500]
        assert result["first"] == "2025-10-27T12:00:20.000000Z"
        assert result["last"] == "2025-10-27T12:00:30.000000Z"
        assert [row["t"] for row in result["hearings"]] == [result["last"], result["first"]]
        assert result["key"] == result["hearings"][0]["key"]
        older = search(frequencies=[{"hz": 150012500}])
        assert older["count"] == 1 and older["key"] == result["hearings"][1]["key"]
        item = {"key": older["key"], "recording": older["recording"]}
        change(client, "correction", "umbrella", subject="text", items=[item])
        corrected = search(words=[{"place": "correction", "text": "umbrella"}])
        assert corrected["hearings"] == older["hearings"]
        assert search(has=["correction"])["hearings"] == older["hearings"]
        assert received == [MESSAGE, "car"]
    finally:
        remove(world, extra.name)
        catch_up(world)


def test_repeated_hearings_do_not_fill_lexical_limit(world, browser):
    client, received = browser
    extra = data.Recording("repeated-code", "EX-Receiver-2", NOON, data.PAGER)
    repeated = "Please move vehicle Falcon"
    other = "Please move the second vehicle with the Falcon sign"
    for second in range(1, 202):
        extra.heard("pocsag", second, decoded={"text": repeated})
    extra.heard("pocsag", 202, decoded={"text": other})
    load(world, extra)
    try:
        catch_up(world)
        assert client.post(BASE + "meaning/settings", json=OPTIONS).is_success
        quote = client.get(BASE + "coverage").json()["preview"]["quote"]
        assert client.post(BASE + "meaning/index", json={"quote": quote}).is_success
        assert received.count(repeated) == received.count(other) == 1
        # Both vectors are orthogonal to the query. Only lexical matches can
        # recover the longer message after the higher scoring repeated one.
        reply = client.post(BASE + "meaning/query", json={"q": "Falcon", "send": True})
        assert reply.is_success, reply.json()
        hits = [(item["passage"], item["count"]) for item in reply.json()["items"]]
        assert hits == [(repeated, 201), (other, 1)]
    finally:
        remove(world, extra.name)
        catch_up(world)


def test_hybrid_code_beats_paraphrase(world, browser):
    client, received = browser
    extra = data.Recording("hybrid", "EX-Receiver-2", NOON, data.PAGER)
    exact = "Please move the vehicle Falcon"
    similar = "Please move the bird"
    extra.heard("pocsag", 1, decoded={"text": exact})
    extra.heard("pocsag", 2, decoded={"text": similar})
    load(world, extra)
    try:
        catch_up(world)
        assert client.post(BASE + "meaning/settings", json=OPTIONS).is_success
        quote = client.get(BASE + "coverage").json()["preview"]["quote"]
        assert client.post(BASE + "meaning/index", json={"quote": quote}).is_success
        # The gateway puts the named vehicle at right angles to the query.
        # Only the document index can recover it, ahead of the nearer bird.
        path = BASE + "meaning/query"
        asked = {"q": "Falcon kind:message", "filter": {"types": ["pocsag"]}}
        preview = client.post(path, json=asked).json()
        assert preview["query"] == "Falcon" and preview["hybrid"]
        assert preview["read"][1]["filter"]["kinds"] == ["message"]
        assert preview["filter"]["types"] == ["pocsag"]
        reply = client.post(path, json=asked | {"send": True})
        assert reply.is_success, reply.json()
        assert reply.json()["read"] == preview["read"]
        assert [item["passage"] for item in reply.json()["items"]] == [exact, similar]
        plain = client.post(path, json=asked | {"hybrid": False}).json()
        assert not plain["hybrid"] and [item["passage"] for item in plain["items"]] == [similar]
        assert received[-1] == "Falcon" and received.count("Falcon") == 1
    finally:
        remove(world, extra.name)
        catch_up(world)


def test_ranked_uses_nearest_index_with_filters(world, browser, monkeypatch):
    client, received = browser
    pg = world.pg
    recording = data.Recording("nearest", "EX-Receiver-2", NOON, data.PAGER)
    texts = [f"Please mark this trail with flag {i}" for i in range(62)]
    for i, text in enumerate(texts):
        recording.heard("pocsag", i + 10, decoded={"text": text})
    recording.heard("pocsag", 80, channel=1, decoded={"text": texts[0]})
    recording.heard("pocsag", 81, channel=1, decoded={"text": "Please mark the other trail"})
    recording.heard("pocsag", 82, decoded={"text": "Please mark the unindexed trail"})
    for i in range(1001):
        recording.heard("example", i + 100, decoded={"type": "state"})

    plans = []
    short_walk = False
    execute = AsyncServerCursor.execute

    async def explain(cur, sql, params=None, **kwargs):
        if cur.name == "ranked":
            # Limit the graph walk so the nearest index alone cannot fill
            # the page. The bounded candidate lookup must supply the rest.
            if short_walk:
                await cur.connection.execute("SET LOCAL hnsw.ef_search=1")
                await cur.connection.execute("SET LOCAL hnsw.max_scan_tuples=1")
            plan = await (
                await cur.connection.execute(
                    b"EXPLAIN (FORMAT JSON) DECLARE ranked_probe CURSOR FOR " + sql, params
                )
            ).fetchone()
            assert plan is not None
            plans.append(plan[0][0]["Plan"])
        return await execute(cur, sql, params, **kwargs)

    load(world, recording)
    try:
        catch_up(world)
        assert client.post(BASE + "meaning/settings", json=OPTIONS).is_success
        [model] = pg.execute(
            """INSERT INTO radio.embedding_model(name,dimensions)
            VALUES(%s,1024) RETURNING id""",
            (MODEL,),
        ).fetchone()
        # There are many vectors with no matching hearing (including closer ones
        # than any eligible passage). No request to a vector service is needed.
        pg.execute(
            """INSERT INTO radio.embedding(text_hash,model,vec)
            SELECT left(md5('invented vector '||i),32)::uuid,%s,
                (ARRAY[1, CASE WHEN i<=100 THEN i/1000.0 ELSE 1.5+i/4000.0 END]::real[]
                    || array_fill(0::real,ARRAY[1022]))::halfvec
            FROM generate_series(1,4096) i""",
            (model,),
        )
        pg.execute(
            """INSERT INTO radio.embedding(text_hash,model,vec)
            SELECT left(encode(sha256(convert_to(text,'UTF8')),'hex'),32)::uuid,%s,
                (ARRAY[1, CASE WHEN text LIKE '%%flag %%' THEN
                    0.4+substring(text FROM '[0-9]+$')::int/100.0 ELSE 0 END]::real[]
                    || array_fill(0::real,ARRAY[1022]))::halfvec
            FROM (SELECT DISTINCT text FROM radio.document WHERE text=ANY(%s)
                UNION ALL SELECT 'trail') x""",
            (model, [*texts, "Please mark the other trail"]),
        )
        pg.execute("ANALYZE radio.embedding; ANALYZE viewer_derived.coverage_passage")
        monkeypatch.setattr(AsyncServerCursor, "execute", explain)
        query = {"q": "trail", "filter": {"frequencies": [{"hz": 150000000}]}}
        reply = client.post(BASE + "meaning/query", json=query)
        assert reply.is_success, reply.json()
        nodes = plans.copy()
        for node in nodes:
            nodes.extend(node.get("Plans", ()))
        assert any(node.get("Index Name") == "embedding_near" for node in nodes), (
            "meaning ranking did not use embedding_near"
        )
        assert not any(
            node.get("Relation Name") == "embedding" and node["Node Type"] == "Seq Scan"
            for node in nodes
        )
        assert len(plans) == 1, "the indexed page fell back to an exact scan"
        first = reply.json()
        assert first["more"] and first["partial"]
        assert [(item["passage"], item["count"]) for item in first["items"]] == [
            (text, 1) for text in texts[:50]
        ]
        second = client.post(BASE + "meaning/query", json=query | {"after": first["after"]})
        assert second.is_success, second.json()
        assert [item["passage"] for item in second.json()["items"]] == texts[50:]
        assert second.json()["partial"] and not second.json()["more"] and not received
        # Every flag mentions the query. Repeat without the lexical leg so
        # those hits cannot mask an omission from the vector candidates.
        plans.clear()
        short_walk = True
        plain = client.post(BASE + "meaning/query", json=query | {"hybrid": False})
        assert plain.is_success, plain.json()
        assert plain.json()["items"] == first["items"] and not received
        assert len(plans) == 1, "bounded recovery must not repeat the whole ranking"
    finally:
        remove(world, recording.name)
        catch_up(world)


@pytest.mark.parametrize("hybrid", [True, False])
@pytest.mark.parametrize("change", ["delete", "private", "replace"])
def test_meaning_more_after_boundary_changes(world, browser, hybrid, change):
    client, received = browser
    archive = data.Recording(f"cursor-archive-{change}", "EX-Receiver-2", NOON, data.PAGER)
    boundary = data.Recording(f"cursor-boundary-{change}", "EX-Receiver-8", NOON, data.PAGER)
    texts = [f"Please move car to gate {i}" for i in range(55)]
    for i, text in enumerate(texts):
        target = boundary if i in (5, 54) else archive
        target.heard("flex", 10 + i, decoded={"text": text})
    # A previously seen digest can fall behind the boundary when its newest
    # hearing disappears. It must not be shown again on More.
    archive.heard("flex", 2, decoded={"text": texts[54]})
    if change == "replace":
        archive.heard("flex", 1, decoded={"text": texts[5]})
        for i in range(1001):
            archive.heard("example", i + 100, decoded={"type": "state"})
    load(world, archive)
    load(world, boundary)
    try:
        catch_up(world)
        options = OPTIONS | {"daily": 1000, "allowed": ["flex"]}
        assert client.post(BASE + "meaning/settings", json=options).is_success
        quote = client.get(BASE + "coverage").json()["preview"]["quote"]
        assert client.post(BASE + "meaning/index", json={"quote": quote}).is_success
        path = BASE + "meaning/query"
        asked = {"q": "car", "hybrid": hybrid}
        first = client.post(path, json=asked | {"send": True}).json()
        assert [item["passage"] for item in first["items"]] == texts[::-1][:50]
        more = asked | {"after": first["after"]}
        if change == "private":
            world.pg.execute("""UPDATE radio.event SET encrypted=true WHERE recording_id IN
                (SELECT id FROM radio.recording WHERE radio='EX-Receiver-8')""")
        elif change == "replace":
            boundary.rows.clear()
            boundary.heard("flex", 75, decoded={"text": texts[5]})
            load(world, boundary, version="2")
        else:
            remove(world, boundary.name)
        catch_up(world)
        assert client.post(path, json=more | {"hybrid": not hybrid}).status_code == 409
        second = client.post(path, json=more)
        assert second.is_success, second.json()
        assert [item["passage"] for item in second.json()["items"]] == texts[4::-1]
        assert not second.json()["more"] and received.count("car") == 1
    finally:
        remove(world, boundary.name)
        remove(world, archive.name)
        catch_up(world)


def test_meaning_continuations_replay_or_expire(world, browser):
    client, received = browser
    archive = data.Recording("cursor-replay", "EX-Receiver-2", NOON, data.PAGER)
    texts = [f"Please move car to gate {i}" for i in range(105)]
    for i, text in enumerate(texts):
        archive.heard("flex", i + 10, decoded={"text": text})
    load(world, archive)
    try:
        catch_up(world)
        options = OPTIONS | {"daily": 2000, "allowed": ["flex"]}
        assert client.post(BASE + "meaning/settings", json=options).is_success
        for _ in range(2):
            quote = client.get(BASE + "coverage").json()["preview"]["quote"]
            assert client.post(BASE + "meaning/index", json={"quote": quote}).is_success
        path = BASE + "meaning/query"
        first = client.post(path, json={"q": "car", "send": True}).json()
        more = {"q": "car", "after": first["after"]}
        second = client.post(path, json=more).json()
        third = client.post(path, json={"q": "car", "after": second["after"]}).json()
        passages = [item["passage"] for page in (first, second, third) for item in page["items"]]
        assert passages == texts[::-1] and not third["more"]
        assert client.post(path, json=more).json()["items"] == second["items"]
        restarted = world.browser()
        expired = restarted.post(path, json=more | {"send": True})
        assert expired.status_code == 410 and expired.json()["error"]["code"] == "list_expired"
        assert received.count("car") == 1
    finally:
        remove(world, archive.name)
        catch_up(world)


def test_more_texts_while_recordings_arrive(world, browser):
    client, received = browser
    busy = data.Recording("many", "EX-Receiver-2", NOON, data.PAGER)
    late = data.Recording("late", "EX-Receiver-4", NOON, data.PAGER)
    texts = [f"Please move the vehicle to gate {i}" for i in range(55)]
    for i, text in enumerate(texts):
        busy.heard("pocsag", i + 10, decoded={"text": text})
    busy.heard("pocsag", 80, decoded={"text": texts[-1]})
    late.heard("pocsag", 90, decoded={"text": texts[0]})
    load(world, busy)
    try:
        catch_up(world)
        assert client.post(BASE + "meaning/settings", json=OPTIONS | {"daily": 1000}).is_success
        quote = client.get(BASE + "coverage").json()["preview"]["quote"]
        assert client.post(BASE + "meaning/index", json={"quote": quote}).is_success
        first = client.post(BASE + "meaning/query", json={"q": "car", "send": True}).json()
        assert [item["passage"] for item in first["items"]] == texts[::-1][:50]
        assert first["more"] and first["after"]
        load(world, late)
        catch_up(world)
        next_page = {"q": "car", "after": first["after"]}
        second = client.post(BASE + "meaning/query", json=next_page).json()
        assert [item["passage"] for item in second["items"]] == [*texts[4::-1], MESSAGE]
        assert not second["more"] and second["after"] is None
        assert (
            client.post(
                BASE + "meaning/query", json=next_page | {"q": "boat", "send": True}
            ).status_code
            == 409
        )
        assert received[-1] == "car" and received.count("car") == 1
    finally:
        remove(world, busy.name)
        remove(world, late.name)
        catch_up(world)
