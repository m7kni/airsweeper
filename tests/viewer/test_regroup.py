"""A new burst must not rewrite earlier conversation rows."""

from datetime import timedelta

from tests.reader_results import publisher
from tests.viewer.data import Recording, calls
from tests.viewer.test_calls import database, group, world
from tests.viewer.test_edits import World, digest
from tests.viewer.test_refresh import load, remove

__all__ = ["database", "world"]


def test_replace_primary_keeps_other_receiver(world: World) -> None:
    pg = world.pg
    talk, _, _ = calls.recordings()
    primary, peer, rid, reader, survivor = (
        pg.execute("""SELECT m.copy_of,m.call,e.recording_id,d.name,s.id
        FROM radio.conversation_members m JOIN radio.event e ON e.id=m.copy_of
        JOIN radio.event other ON other.id=m.call JOIN radio.decoder d ON d.id=e.decoder_id
        JOIN radio.recording r ON r.id=e.recording_id JOIN radio.recording s ON s.id=other.recording_id
        WHERE r.radio<>s.radio""").fetchone()
    )

    def membership():
        return pg.execute(
            """SELECT conversation,ordinal,copy_of FROM radio.conversation_members
            WHERE call=%s""",
            (peer,),
        ).fetchone()

    def revision():
        return pg.execute(
            """SELECT d.revision FROM radio.dirty_day d JOIN radio.event e
            ON d.day=(e.t AT TIME ZONE 'Europe/London')::date WHERE e.id=%s""",
            (peer,),
        ).fetchone()

    name, position, link = membership()
    assert link == primary
    before = revision()
    load(world, talk, "2")
    assert pg.execute("SELECT FROM radio.call WHERE event_id=%s", (primary,)).fetchone() is None
    assert membership() == (name, position, None), "replacement removed the surviving membership"
    assert revision() != before
    assert {row[0] for row in pg.execute("SELECT recording_id FROM radio.regroup")} == {
        rid,
        survivor,
    }
    group(world)
    restored = membership()
    assert restored[:2] == (name, position) and restored[2] not in (None, primary)
    assert not pg.execute("SELECT recording_id FROM radio.regroup").fetchall()

    # A reader can also publish an empty result. Regroup the surviving call
    # under its own key once there is no replacement for the first receiver.
    before = revision()
    publisher(pg, world.folder)(digest("owner " + talk.name), reader, [], recording=talk.source)
    assert membership() == (name, position, None)
    assert revision() != before
    group(world)
    (key,) = pg.execute("SELECT event_key FROM radio.event WHERE id=%s", (peer,)).fetchone()
    assert membership() == (key, 0, None)


def test_receiver_correction_reconsiders_copies(world: World) -> None:
    pg = world.pg
    call, recording, original, corrected = pg.execute(
        """SELECT m.call,r.id,r.radio,s.radio FROM radio.conversation_members m
        JOIN radio.event a ON a.id=m.call JOIN radio.event b ON b.id=m.copy_of
        JOIN radio.recording r ON r.id=a.recording_id JOIN radio.recording s ON s.id=b.recording_id
        WHERE r.radio<>s.radio LIMIT 1"""
    ).fetchone()

    def correct(receiver):
        pg.execute("UPDATE radio.recording SET radio=%s WHERE id=%s", (receiver, recording))
        group(world)
        return pg.execute(
            "SELECT copy_of FROM radio.conversation_members WHERE call=%s", (call,)
        ).fetchone()[0]

    assert correct(corrected) is None, "copy survived a receiver correction"
    assert correct(original) is not None


def test_distant_call_keeps_conversations(world: World) -> None:
    def versions() -> dict:
        return dict(world.pg.execute("SELECT id,xmin::text FROM radio.conversations"))

    before = versions()
    assert before
    source = calls.recordings()[0]
    later = Recording("later", source.receiver, source.start + timedelta(days=1), source.centre)
    later.add("calls", "dmr", 1, 1, seconds=3, status="ok", source="EX-101")
    load(world, later)
    group(world)
    after = versions()
    assert len(after) == len(before) + 1
    assert before.items() <= after.items(), "unrelated conversations were rewritten"
    group(world)
    assert versions() == after
    remove(world, later.name)
    group(world)
    assert versions() == before
