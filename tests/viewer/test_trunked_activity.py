"""Trunked filters, observed affiliations and playback hints through the viewer API."""

from psycopg.types.json import Jsonb

from tests.viewer.data import trunked
from tests.viewer.test_edits import World, change, world
from tests.viewer.test_refresh import catch_up, load
from tests.viewer.test_trunked import ask

pytest_plugins = ["tests.test_listen_search"]
__all__ = ["world"]


def test_activity_and_observed_affiliations(world: World) -> None:
    client = world.browser()
    marker = ask(client, "items")["marker"]
    made = trunked.recording("ex-groups")
    for at, frame, group in (
        (1, "registration", "EX-Group"),
        (2, "channel grant", "EX-Group"),
        (3, "channel grant", "EX-Next"),
    ):
        made.heard(
            "dmr",
            at,
            decoded={
                **trunked.GROUP_FIELDS,
                "type": frame,
                "talkgroup": group,
                "slot": 1,
                "channel": 17,
                "grant_slot": 2,
            },
        )
    made.heard(
        "dmr",
        4,
        decoded={
            "type": "text",
            "text": "Invented private call",
            "source": "EX-Handset",
            "destination": "EX-Peer",
            "group": False,
        },
    )
    load(world, made)
    filters = {"activity": "grant", "talkgroup": "EX-Group"}
    [grant] = ask(client, "items", view="timeline", **filters)["items"]
    assert (grant["activity"], grant["slot"], grant["grant_channel"], grant["grant_slot"]) == (
        "grant",
        "1",
        17,
        2,
    )
    assert grant["audio"] is grant["snippet"] is None
    assert ask(client, "arrivals", **filters, marker=marker)["count"] == 1
    assert ask(client, "items", **filters, marker=marker)["items"] == []
    assert (
        client.get("/api/v1/trunked/items", params={**filters, "group": trunked.GROUP}).status_code
        == 400
    )

    for refreshed in (False, True):
        if refreshed:
            catch_up(world)
            world.pg.execute("REVOKE SELECT ON radio.event_party FROM example_read")
        assert ask(client, "summary", view="timeline", **filters)["breakdown"] == [
            {"label": "grant", "events": 1}
        ]
        assert ask(client, "summary", view="frames", talkgroup=trunked.GROUP)["events"] == 2
        latest = ask(client, "summary", view="affiliations")
        assert latest["total"] == 1 and latest["events"] == 4
        [row] = latest["rows"]
        assert row["unit"]["id"] == trunked.RADIO
        assert row["talkgroup"]["id"] == "dmr-group::EX-Next"
        assert row["last"] == "2025-01-05T00:00:03.000000Z"
        [older] = ask(client, "summary", view="affiliations", **filters)["rows"]
        assert older["talkgroup"]["id"] == trunked.GROUP
        assert older["last"] == "2025-01-05T00:00:02.000000Z"


def test_call_snippets_follow_content_rules(world: World) -> None:
    made = trunked.recording("ex-snippets")
    made.add(
        "calls", "dmr", 1, seconds=4, status="audio", file="ex-clear.mp3", **trunked.GROUP_FIELDS
    )
    made.add(
        "calls", "dmr", 6, seconds=2, status="encrypted", encrypted=True, **trunked.GROUP_FIELDS
    )
    made.add("calls", "dmr", 9, seconds=3, status="failed", **trunked.GROUP_FIELDS)
    load(world, made)
    world.pg.execute(
        """INSERT INTO radio.transcript(event_key,model,version,state,text,attempts,
        priority,settings,run_started,source,digest)
        SELECT event_key,'model-a','1','done',%s,1,1,'{}',now(),'example','example'
        FROM radio.event WHERE seconds=4""",
        ("Invented words. " * 20,),
    )
    client = world.browser()

    def timeline():
        return ask(client, "items", view="timeline", activity="call")["items"]

    missing, encrypted, clear = timeline()
    assert (missing["audio"], encrypted["audio"], clear["audio"]) == (
        "not_stored",
        "encrypted",
        "stored",
    )
    assert missing["snippet"] is encrypted["snippet"] is None
    assert clear["seconds"] == 4 and "Invented words" in clear["snippet"]
    assert len(clear["snippet"]) == 160
    # A previously joined document can remain when the call's eligibility changes.
    world.pg.execute("""UPDATE radio.call SET restricted=true FROM radio.event e
        WHERE call.event_id=e.id AND e.seconds=4""")
    assert timeline()[-1]["snippet"] is None
    world.pg.execute("""UPDATE radio.call SET restricted=false,
        historical_reason='accepted_without_observations',observed_encrypted=NULL,
        observed_available=NULL FROM radio.event e WHERE call.event_id=e.id AND e.seconds=4""")
    world.pg.execute("UPDATE radio.event SET fields=fields-'encrypted' WHERE seconds=4")
    assert timeline()[-1]["snippet"] == clear["snippet"]
    world.pg.execute("""UPDATE radio.event SET fields=fields||'{"encrypted":null}'::jsonb
        WHERE seconds=4""")
    assert timeline()[-1]["snippet"] == clear["snippet"]
    world.pg.execute("""UPDATE radio.event SET fields=fields||'{"encrypted":false}'::jsonb
        WHERE seconds=4""")
    assert timeline()[-1]["snippet"] == clear["snippet"]
    world.pg.execute("UPDATE radio.transcript SET text='ex-clear.mp3'")
    assert "ex-clear.mp3" not in str(timeline())
    world.pg.execute(
        "UPDATE radio.event SET fields=jsonb_build_object('protected',true) WHERE seconds=4"
    )
    protected = timeline()[-1]
    assert protected["audio"] == "encrypted" and protected["snippet"] is None


def test_trunked_channel_names_and_open_suggestions(world: World) -> None:
    made = trunked.recording("ex-named")
    for second, channel, name in ((1, 0, "ex-named-a.mp3"), (10, 1, "ex-named-b.mp3")):
        made.add(
            "calls",
            "dmr",
            second,
            channel,
            seconds=4,
            status="audio",
            file=name,
            **trunked.GROUP_FIELDS,
        )
    load(world, made)
    catch_up(world)
    client = world.browser()
    change(client, "name", "Example Fire", subject="channel:dmr:450000000")
    world.pg.execute(
        "INSERT INTO viewer.name_target(subject,uses,frames,tunings) VALUES "
        "(%s,10,0,'{}') ON CONFLICT DO NOTHING",
        ("channel:dmr:450012500",),
    )
    world.pg.execute(
        "INSERT INTO viewer.name_candidate(subject,priority,fingerprint,proposal) VALUES (%s,0,%s,%s)",
        (
            "channel:dmr:450012500",
            "fingerprint-example-side",
            Jsonb(
                {
                    "name": "Example Side",
                    "source": "Example notebook",
                    "version": "1",
                    "for": ["Example reason"],
                    "against": ["Example limit"],
                    "context_only": False,
                }
            ),
        ),
    )

    items = {row["freq_hz"]: row for row in ask(client, "items", view="timeline")["items"]}
    assert items[450000000]["protocol"] == "dmr"
    assert items[450000000]["channel_name"] == "Example Fire"
    assert items[450012500]["channel_name"] is None
    assert items[450012500]["suggestion"]["label"] == "Example Side"
    assert items[450012500]["suggestion"]["subject"] == "channel:dmr:450012500"

    summary = {row["freq_hz"]: row for row in ask(client, "summary", view="channels")["rows"]}
    assert summary[450000000]["protocol"] == "dmr"
    assert summary[450000000]["channel_name"] == "Example Fire"
    assert summary[450012500]["channel_name"] is None
    assert summary[450012500]["suggestion"]["label"] == "Example Side"
