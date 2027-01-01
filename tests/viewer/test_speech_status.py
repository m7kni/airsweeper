"""Compare the Coverage API and the speech queue on invented calls."""

import json
import subprocess
import sys
from pathlib import Path

from jsonschema import Draft202012Validator

from airsweeper import listen_conversations
from airsweeper.listen import transcript_queue
from tests.viewer import data
from tests.viewer.data import calls
from tests.viewer.test_edits import EVENT_READS, World, world
from tests.viewer.test_refresh import catch_up, load

__all__ = ["world"]
pytest_plugins = ["tests.test_listen_search"]

AIR = "atc-whisper"
GENERAL = "cohere-transcribe-2"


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

    def expect(waiting: int, done: int, not_allowed: int):
        reply = report()
        assert "speech_queue" in reply, "coverage omits per-model speech status"
        models = [
            {"model": AIR, "done": 1, "no_speech": 1, "waiting": 0, "failed": 0, "not_allowed": 0},
            {
                "model": GENERAL,
                "done": done,
                "no_speech": 0,
                "waiting": waiting,
                "failed": 2,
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
            "failed": 2,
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
    before = expect(waiting=3, done=0, not_allowed=5)
    assert any(
        row["field"] == "Speech" and row["model"] == AIR and row["waiting"]
        for row in before["rows"]
    ), "the example must have speech that has not reached the word index"

    [job] = [j for j in transcript_queue.pending(pg, GENERAL, 30) if j.reuse]
    assert transcript_queue.save(pg, job, "", None, [], None)
    expect(waiting=2, done=1, not_allowed=5)
    # An old digest is not a valid copy, even with transcript text on both receptions.
    pg.execute(
        "UPDATE transcript SET digest='replaced' WHERE event_key=%s AND model=%s",
        (job.key, GENERAL),
    )
    expect(waiting=3, done=0, not_allowed=5)
    assert transcript_queue.save(pg, job, "", None, [], None)
    pg.execute(
        """INSERT INTO viewer.reception_choice
           SELECT array_agg(e.event_key||r.uid::text ORDER BY e.event_key||r.uid::text),NULL
           FROM call c JOIN event e ON e.id=c.event_id JOIN recording r ON r.id=e.recording_id
           WHERE c.mp3 LIKE '%%ex-lamp-source.mp3' OR c.mp3 LIKE '%%ex-lamp-copy.mp3'"""
    )
    expect(waiting=3, done=1, not_allowed=5)

    document = client.get("/api/v1/openapi.json").json()
    schema = document["paths"][path]["get"]["responses"]["200"]["content"]["application/json"][
        "schema"
    ]
    validator = Draft202012Validator(document).evolve(schema=schema["properties"]["speech_queue"])
    validator.validate(report()["speech_queue"])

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
    monkeypatch.setattr(speech_status, "_CALL_LIMIT", 2)
    too_large = report()["speech_queue"]
    assert too_large == {"state": "too_large", "models": []}
    validator.validate(too_large)

    async def bounded(conn):
        before = await (await conn.execute(EVENT_READS)).fetchone()
        assert (await speech_status.project(conn)).state == "too_large"
        after = await (await conn.execute(EVENT_READS)).fetchone()
        assert before == after, "speech revisited events after the call probe hit its limit"

    world.run(bounded)
