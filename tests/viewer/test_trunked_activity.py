"""Trunked filters, observed affiliations and playback hints through the viewer API."""

from psycopg.types.json import Jsonb

from tests.viewer import data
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


def test_signalling_metadata_and_default_channel_clear_calls(world: World) -> None:
    made = trunked.recording("ex-signalling")
    made.heard(
        "dmr",
        1,
        decoded={
            "type": "channel grant",
            "opcode": "3",
            "service": "test service",
            "colour": 4,
            "network": 72,
            "site": 6,
            "manufacturer": "Example",
            "channel": 12,
            "grant_slot": 1,
            "slot": 2,
            **trunked.GROUP_FIELDS,
        },
    )
    made.heard(
        "dmr",
        2,
        decoded={
            "type": "control",
            "opcode": "SLC",
            "service": "short link control",
            "colour": 4,
            **trunked.GROUP_FIELDS,
        },
    )
    made.heard("nxdn-data", 3, channel=1, decoded={"type": "control", "ran": 19, "site": 4})
    made.heard(
        "tetra",
        4,
        channel=2,
        decoded={"type": "control", "mcc": 1, "mnc": 2, "location_area": 3, "colour_code": 7},
    )
    made.heard(
        "dmr",
        5,
        decoded={
            "type": "control",
            "opcode": "9",
            "command": "Invented hidden command",
            "service_class": "Invented hidden class",
            "site_code": "Invented hidden site",
            "colour": 4,
            "protected": True,
        },
    )
    made.add(
        "calls",
        "dmr",
        10,
        channel=0,
        seconds=3,
        status="audio",
        file="ex-clear.mp3",
        **trunked.GROUP_FIELDS,
    )
    made.add(
        "calls",
        "dmr",
        14,
        channel=0,
        seconds=2,
        status="encrypted",
        encrypted=True,
        text=trunked.HIDDEN,
        **trunked.GROUP_FIELDS,
    )
    load(world, made)
    client = world.browser()
    frames = ask(client, "items", view="frames", limit=100)["items"]
    dmr = next(row for row in frames if row["system"] == "DMR" and row["opcode"] == "3")
    assert (
        dmr["service"],
        dmr["colour"],
        dmr["network"],
        dmr["site"],
        dmr["manufacturer"],
    ) == ("test service", "4", "72", "6", "Example")
    assert dmr["detail"] == (
        "Opcode 3 · Service test service · Colour 4 · Network 72 · Site 6 · "
        "Manufacturer Example · Channel 12 · Slot 1"
    )
    slc = next(row for row in frames if row["opcode"] == "SLC")
    assert slc["detail"] == "Opcode SLC · Service short link control · Colour 4"
    nxdn = next(row for row in frames if row["system"] == "NXDN")
    assert (nxdn["network"], nxdn["site"], nxdn["detail"]) == (
        "19",
        "4",
        "Network 19 · Site 4",
    )
    tetra = next(row for row in frames if row["system"] == "TETRA")
    assert (tetra["colour"], tetra["network"], tetra["site"]) == ("7", "1:2", "3")
    assert tetra["detail"] == "Colour 7 · Network 1:2 · Site 3"
    protected = next(row for row in frames if row["opcode"] == "9")
    assert (protected["service"], protected["site"]) == (None, None)
    assert protected["detail"] == "Opcode 9 · Colour 4"
    assert "Invented hidden" not in str(frames)
    assert trunked.HIDDEN not in str(frames)

    for refreshed in (False, True):
        if refreshed:
            catch_up(world)
        channels = ask(client, "summary", view="channels", sort="-events")["rows"]
        [channel] = [
            row for row in channels if row["freq_hz"] == data.TRUNKED and row["system"] == "DMR"
        ]
        assert (channel["calls"], channel["clear_calls"]) == (2, 1)
        overview = ask(client, "summary", view="overview")["channels"]["rows"]
        [top] = [
            row for row in overview if row["freq_hz"] == data.TRUNKED and row["system"] == "DMR"
        ]
        assert top["clear_calls"] == 1
    catch_up(world)
    world.pg.execute(
        "UPDATE viewer_derived.trunked_total SET encrypted=NULL WHERE projection='channel'"
    )
    channels = ask(client, "summary", view="channels", sort="-events")["rows"]
    [channel] = [
        row for row in channels if row["freq_hz"] == data.TRUNKED and row["system"] == "DMR"
    ]
    assert channel["clear_calls"] == 1
    overview = ask(client, "summary", view="overview")["channels"]["rows"]
    [top] = [row for row in overview if row["freq_hz"] == data.TRUNKED and row["system"] == "DMR"]
    assert top["clear_calls"] == 1


def test_trunked_totals_revision_rebuilds_legacy_rows(world: World) -> None:
    made = trunked.recording("ex-legacy-totals")
    made.add(
        "calls",
        "dmr",
        1,
        seconds=3,
        status="audio",
        file="ex-clear.mp3",
        **trunked.GROUP_FIELDS,
    )
    made.add(
        "calls",
        "dmr",
        5,
        seconds=2,
        status="encrypted",
        encrypted=True,
        **trunked.GROUP_FIELDS,
    )
    load(world, made)
    catch_up(world)
    # Rewrite the archive as the previous totals revision left it: channel rows
    # without protection, stamped under the old step name.
    world.pg.execute(
        "UPDATE viewer_derived.trunked_total SET encrypted=NULL WHERE projection='channel'"
    )
    world.pg.execute(
        """INSERT INTO viewer_derived.loaded(step,recording,stamp,clips,at)
        SELECT 'trunked-totals',recording,stamp,clips,at FROM viewer_derived.loaded
        WHERE step='trunked-totals-v2'"""
    )
    world.pg.execute("DELETE FROM viewer_derived.loaded WHERE step='trunked-totals-v2'")
    client = world.browser()

    def channel_clear_calls() -> int:
        [channel] = [
            row
            for row in ask(client, "summary", view="channels", sort="-events")["rows"]
            if row["freq_hz"] == data.TRUNKED and row["system"] == "DMR"
        ]
        return channel["clear_calls"]

    assert channel_clear_calls() == 1
    [top] = [
        row
        for row in ask(client, "summary", view="overview")["channels"]["rows"]
        if row["freq_hz"] == data.TRUNKED and row["system"] == "DMR"
    ]
    assert top["clear_calls"] == 1

    catch_up(world)
    assert world.pg.execute(
        "SELECT count(*) FROM viewer_derived.loaded WHERE step='trunked-totals'"
    ).fetchone() == (0,)
    assert world.pg.execute(
        """SELECT count(*) FROM viewer_derived.trunked_total
        WHERE projection='channel' AND encrypted IS NULL"""
    ).fetchone() == (0,)
    assert channel_clear_calls() == 1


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
