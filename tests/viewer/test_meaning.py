"""The local stand-in records invented inputs only. No network service."""

import os
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import pytest

from airsweeper.viewer import meaning
from tests.viewer import data
from tests.viewer.data import servers
from tests.viewer.test_edits import World
from tests.viewer.test_refresh import catch_up, load, remove
from tests.viewer.test_search import NOON, made_world, transcribe

BASE = "/api/v1/"
MESSAGE = "Please move the vehicle"
SPEECH = "There is smoke on the road"
OPTIONS = {"enabled": True, "allowed": ["pocsag", "dmr"], "daily": 50, "speech": False}


@pytest.fixture(scope="module")
def world(tmp_path_factory: pytest.TempPathFactory) -> Iterator[World]:
    if os.getenv("TEST_PARADEDB") != "1":
        pytest.skip("set TEST_PARADEDB=1 with Docker and the search extra")
    folder = tmp_path_factory.mktemp("meaning")
    folder.chmod(0o700)
    with servers.paradedb() as (_, dsn), servers.connect(dsn) as pg:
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


@pytest.fixture
def browser(world: World, monkeypatch: pytest.MonkeyPatch) -> tuple[Any, list[str]]:
    world.pg.execute("TRUNCATE viewer_derived.meaning_spend,viewer_derived.meaning_index")
    world.pg.execute(
        "UPDATE viewer_derived.meaning_settings SET enabled=DEFAULT,daily=DEFAULT,speech=DEFAULT,allowed=DEFAULT"
    )
    received = []
    standin = meaning.local

    def record(texts):
        received.extend(texts)
        return standin(texts)

    monkeypatch.setattr(meaning, "local", record)
    return world.browser(), received


def test_preview_and_consent(browser):
    client, received = browser
    post = lambda path, **data: client.post(BASE + "meaning/" + path, json=data)
    report = lambda: client.get(BASE + "coverage").json()
    assert not report()["enabled"]
    assert post("query", q="car", send=True).status_code == 409
    assert post("index", quote=report()["preview"]["quote"]).status_code == 409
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
    assert cost["words"] == 6
    assert post("index", quote=cost["quote"]).is_success
    assert received == [MESSAGE, "car", "car", SPEECH]
    assert post("query", q="fire", send=True).json()["items"][0]["passage"] == SPEECH
    assert post("settings", **OPTIONS).is_success
    assert not post("query", q="fire", send=True).json()["items"]
    assert report()["spent"] == 14  # ten indexed words and four queries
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
                lambda c: (
                    c.post(BASE + "meaning/query", json={"q": "car", "send": True}).status_code
                ),
                [client, other],
            )
        )
    assert sorted(codes) == [200, 409] and received == ["car"]


def test_interruption_and_outage(world, browser, monkeypatch):
    client, _ = browser
    assert client.post(BASE + "meaning/settings", json=OPTIONS | {"daily": 5}).is_success

    def down(texts):
        raise ConnectionError

    monkeypatch.setattr(meaning, "local", down)
    preview = client.get(BASE + "coverage").json()["preview"]
    assert client.post(BASE + "meaning/index", json={"quote": preview["quote"]}).status_code == 503
    report = client.get(BASE + "coverage").json()
    assert report["spent"] == 4 and report["preview"]["rows"][0]["failed"] == 1

    def crash(texts):
        raise RuntimeError("interrupted")

    monkeypatch.setattr(meaning, "local", crash)
    query = {"q": "car", "send": True}
    with pytest.raises(RuntimeError, match="interrupted"):
        client.post(BASE + "meaning/query", json=query)
    restarted = world.browser()
    assert restarted.post(BASE + "meaning/query", json=query).status_code == 409
    for mode, q in [("exact", "vehicle"), ("fuzzy", "vehicel")]:
        assert restarted.get(BASE + "search", params={"q": q, "mode": mode}).json()["items"]
