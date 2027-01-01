"""Clear digital calls keep their audio, speech and local search value. All inputs are invented."""

import asyncio
import json
from dataclasses import replace
from datetime import UTC, datetime
from uuid import UUID

import numpy as np
import psycopg
import pytest

from airsweeper import (
    cli,
    listen,
    listen_automatic,
    listen_embed,
    listen_search,
    listen_store,
    listen_transcribe,
)
from airsweeper.listen import openvino_job, transcript_queue
from airsweeper.synth.base import speech
from airsweeper.viewer import jobs
from airsweeper.viewer.api import items
from airsweeper.viewer.refresh import coverage
from tests.test_dmr_call_time import _input as dmr_input
from tests.viewer.data import Recording, calls
from tests.viewer.data.embeddings import allow
from tests.viewer.data.embeddings import gateway as local_gateway
from tests.viewer.test_edits import World, world
from tests.viewer.test_refresh import catch_up, load

__all__ = ["world"]
pytest_plugins = ["tests.test_listen_search"]

GENERAL = "cohere-transcribe-2"


def test_real_clear_dmr_output_queues_and_displays(postgres, tmp_path, monkeypatch):
    """Use the real DMR reader and writer without replacing its null privacy JSON."""
    pg, dsn = postgres
    iq, _ = dmr_input(monkeypatch, [6], [], [(1, 2, 0.36)])
    samples = tmp_path / "samples.iq"
    iq.astype("<c8").tofile(samples)
    start = datetime(2025, 1, 1, tzinfo=UTC)
    hz = 451_000_000
    cut = listen.Cut(
        samples,
        start,
        48_000,
        hz,
        48_000,
        "cf32_le",
        1.0,
        0,
        len(iq),
        (),
        "EX-synthetic",
        source_samples=len(iq),
    )
    batch = listen._channel(cut, hz, samples, "dmr", "mp3", listen.Dsd(), None, database=True)
    [call] = batch.calls
    assert call["encrypted"] is None and call["status"] == "audio" and call["file"]

    path = tmp_path / "calls.db"
    with listen_store.run(path, {}) as (db, run):
        listen_store.insert(db, run, tmp_path, [("calls", call)], cut.recording())
        assert db.execute("SELECT json_type(fields,'$.encrypted') FROM calls").fetchone()[0] == (
            "null"
        )
    listen_search.initialise(pg)
    listen_search.sync(pg, path)
    # A sealed historical import has no original observation columns. The event
    # and its decoder-produced fields remain exactly as the writer stored them.
    pg.execute("""UPDATE call SET historical_reason='accepted_without_observations',
        observed_encrypted=NULL,observed_available=NULL""")
    assert pg.execute(
        "SELECT jsonb_typeof(fields->'encrypted'),encrypted FROM event"
    ).fetchone() == ("null", False)
    transcript_queue.register(pg, "synthetic")
    assert pg.execute(
        "SELECT state FROM call_transcript WHERE model=%s", (GENERAL,)
    ).fetchone() == ("waiting",)
    jobs = transcript_queue.pending(pg, GENERAL, 1)
    assert len(jobs) == 1, "clear historical DMR call with null encryption was not queued"
    [job] = jobs
    assert job.historical and job.protocol == "dmr"
    reading = {"text": "thank you", "start": 0, "end": 0.1, "confidence": 0.8}
    assert transcript_queue.save(pg, job, "synthetic", "thank you", [reading], None)
    documents = pg.execute(
        "SELECT text FROM document WHERE event_id=%s AND part='transcript'", (job.event,)
    ).fetchall()
    assert len(documents) == 1 and "thank you" in documents[0][0], documents

    async def read_back():
        async with await psycopg.AsyncConnection.connect(dsn.read_text()) as conn:
            await conn.execute("SET search_path=radio,public")
            return await items.details(conn, job.key, UUID(job.recording))

    reply = asyncio.run(read_back())
    assert reply["encrypted"] is False
    assert [one["text"] for one in reply["transcripts"]] == ["thank you"]


@pytest.mark.parametrize("text", ["thank you", "thanks", "goodbye", "bye"])
@pytest.mark.parametrize("reader", ["transcribe", "automatic", "openvino"])
def test_radio_signoffs_are_not_hallucinations(reader, text):
    segment = {"text": text, "start": 0, "end": 3, "confidence": 0.8}
    if reader == "transcribe":
        result = {
            "language": "english",
            "segments": [
                {**segment, "avg_logprob": -0.1, "no_speech_prob": 0.02},
            ],
        }
        audio = speech(np.random.default_rng(3), 24_000, 8_000)
        assert listen_transcribe._candidate(result, audio)[1][0]["text"] == text
    elif reader == "automatic":
        assert listen_automatic._result(text, [segment], "en")[0] == text
    else:
        assert openvino_job._validate_reading(text, [segment]) is None


def _embedding_row(text, *, field="Message", **fields):
    return {
        "field": field,
        "text": text,
        "name": "dmr" if field == "Transcript" else "pocsag",
        "fields": {"encrypted": False, **fields},
        "path": "invented.iq",
        "mp3": "invented.mp3" if field == "Transcript" else None,
    }


@pytest.mark.parametrize(
    "text,field,fields",
    [
        ("xyzzy qvark", "Message", {}),
        ("EX-42/7", "Message", {}),
        ("See https://example.org/EX-42", "Message", {}),
        ("Position 0.25, -0.50", "Message", {}),
        ("Go to 3", "Transcript", {"privacy": "unknown"}),
        ("Please move the vehicle", "Message", {"decoded": {"position_format": "synthetic"}}),
    ],
)
def test_local_embedding_relaxes_text_and_position_filters(text, field, fields):
    row = _embedding_row(text, field=field, **fields)
    assert not listen_embed.safe(row)
    assert listen_embed.safe(row, local=True)


@pytest.mark.parametrize("fields", [{"encrypted": None}, {"decoded": {"encrypted": None}}])
def test_missing_encryption_metadata_does_not_require_legible_prose(fields):
    assert listen_embed.safe(_embedding_row("Go to 3", field="Transcript", **fields))


@pytest.mark.parametrize("text", ["", " \t", "...", "testing", "go " * 12])
def test_local_embedding_keeps_empty_and_noise_guards(text):
    assert not listen_embed.safe(_embedding_row(text), local=True)


@pytest.mark.parametrize(
    "fields",
    [
        {"encrypted": True},
        {"protected": True},
        {"decoded": {"protected": True}},
        {"facts": {"privacy": "encrypted"}},
    ],
)
def test_local_embedding_still_refuses_protected_content(fields):
    assert not listen_embed.safe(_embedding_row("Please move the vehicle", **fields), local=True)


def test_local_embedding_endpoint_receives_previously_filtered_text(postgres, tmp_path):
    pg, dsn = postgres
    accepted = [
        "Please move the vehicle",
        "xyzzy qvark",
        "EX-42/7",
        "See https://example.org/EX-42",
        "Position 0.25, -0.50",
    ]
    made = Recording("local-embed", "EX-synthetic", calls.DAY, calls.CHANNEL)
    for i, text in enumerate([*accepted, "go " * 12]):
        made.heard("pocsag", i + 1, decoded={"text": text})
    path = tmp_path / "messages.db"
    with listen_store.run(path, {}) as (db, run):
        listen_store.insert(db, run, tmp_path, made.rows, made.source)
    listen_search.initialise(pg)
    listen_search.sync(pg, path)
    # A local index can use a passage attached to a synthetic position too.
    pg.execute(
        """INSERT INTO radio.position(event_id,t,geog,format)
        SELECT e.id,e.t,ST_GeogFromText('POINT EMPTY'),'synthetic' FROM radio.event e
        JOIN radio.document d ON d.event_id=e.id WHERE d.text=%s""",
        ("See https://example.org/EX-42",),
    )
    with local_gateway(
        tmp_path, model="example/local:small", dimensions=512, price="0"
    ) as received:
        settings = json.loads((tmp_path / "embedding.json").read_bytes())
        pg.execute(
            """UPDATE radio.embedding_control SET enabled=true,speech=true,
            allowed='{pocsag}',gateway=%s""",
            (listen_embed.gateway(settings),),
        )
        assert (
            cli.main(
                [
                    "listen",
                    "embed",
                    "--dsn-file",
                    str(dsn),
                    "--settings",
                    str(tmp_path / "embedding.json"),
                    "--execute",
                ]
            )
            == 0
        )
    assert sorted(received) == sorted(accepted)


def test_local_viewer_finds_previously_filtered_passage(world: World, monkeypatch):
    """Coverage, indexing, ordinary retrieval and live revalidation share local eligibility."""
    pg = world.pg
    positioned = "Please hide the position"
    made = Recording("local-viewer", "EX-synthetic", calls.DAY, calls.CHANNEL)
    made.heard("pocsag", 1, decoded={"text": "Please move the vehicle"})
    made.heard("pocsag", 2, decoded={"text": positioned})
    load(world, made)
    pg.execute(
        """INSERT INTO radio.position(event_id,t,geog,format)
        SELECT e.id,e.t,ST_GeogFromText('POINT EMPTY'),'synthetic' FROM radio.event e
        JOIN radio.document d ON d.event_id=e.id WHERE d.text=%s""",
        (positioned,),
    )
    catch_up(world)
    allow(pg)
    with local_gateway(
        world.folder, model="example/local:small", dimensions=512, price="0"
    ) as received:
        server = json.loads((world.folder / "embedding.json").read_bytes())
        monkeypatch.setattr(world, "settings", replace(world.settings, embedding=server))
        monkeypatch.setattr(jobs, "settings", world.settings)
        client = world.browser()
        options = {
            "server": True,
            "enabled": True,
            "allowed": ["pocsag"],
            "daily": 1000,
            "speech": False,
        }
        assert client.post("/api/v1/meaning/settings", json=options).is_success
        catch_up(world)
        report = client.get("/api/v1/coverage").json()
        expected = ["Please move the vehicle", positioned]
        assert report["preview"]["count"] == 2, "local viewer coverage omitted a positioned passage"
        assert report["preview"]["tokens"] == sum(map(len, expected)), (
            "local viewer coverage omitted a positioned passage"
        )
        quote = report["preview"]["quote"]
        assert client.post("/api/v1/meaning/index", json={"quote": quote}).json() == {"indexed": 2}
        result = client.post("/api/v1/meaning/query", json={"q": "hide", "send": True}).json()
        assert [one["passage"] for one in result["items"]] == [positioned]
        assert sorted(received[:2]) == sorted(expected) and received[2:] == ["hide"]

        async def no_summary(conn):
            return {"summary": False, "loading": False}

        monkeypatch.setattr(coverage, "status", no_summary)
        live = client.post("/api/v1/meaning/query", json={"q": "hide", "send": False}).json()
        assert [one["passage"] for one in live["items"]] == [positioned]
