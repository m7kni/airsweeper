"""Lookup plans after a real import, including upgrades across the monthly split."""

import shutil

import psycopg
import pytest

from airsweeper import listen_conversations, listen_search
from airsweeper.harvest import evidence, leases, replica
from airsweeper.viewer import migrate
from tests.viewer.data import trunked

pytest_plugins = ["tests.test_listen_search"]


def _indexes(pg):
    # Keep included columns in order too. A plain copy must still reject a UID
    # repeated in *another* recording, so only its first column can be unique.
    rows = pg.execute("""SELECT t.relname,i.indexrelid,i.indisunique,i.indnkeyatts,
        pg_get_expr(i.indpred,i.indrelid),
        ARRAY(SELECT a.attname FROM unnest(i.indkey) WITH ORDINALITY k(n,pos)
              JOIN pg_attribute a ON a.attrelid=t.oid AND a.attnum=k.n ORDER BY pos)
        FROM pg_index i JOIN pg_class t ON i.indrelid=t.oid JOIN pg_class x ON x.oid=i.indexrelid
        JOIN pg_am m ON m.oid=x.relam WHERE t.relnamespace='radio'::regnamespace
        AND t.relname IN ('event','hot_event','frame','archived_fact','position','conversation_members')
        AND i.indisvalid AND m.amname='btree' ORDER BY 1,2""")
    indexes = []
    for table, oid, unique, keys, predicate, columns in rows:
        if columns == ["copy_of"]:
            # Match the grouping migration: a call without a copy needs no entry.
            assert predicate == "(copy_of IS NOT NULL)"
        elif predicate is not None:
            continue
        indexes.append((table, oid, unique, keys, tuple(columns)))
    return indexes


def _plans(pg, monthly):
    # Many calls, one linked copy, one position per call and one rare UID.
    pg.execute("""WITH source AS (SELECT * FROM radio.event WHERE kind='call' LIMIT 1),
        added AS (INSERT INTO radio.event(t,freq_hz,uid,event_key_bytes,recording_id,protocol_id,
                                          decoder_id,kind,checked)
        SELECT t+i*interval '1 second',freq_hz,left(encode(k,'hex'),32)::uuid,k,recording_id,
            protocol_id,decoder_id,kind,checked FROM source,
            (SELECT i,sha256(int8send(i)) k FROM generate_series(1,3000) i) keys
        RETURNING id,t), calls AS (INSERT INTO radio.call(
                event_id,status,observed_encrypted,observed_available,restricted)
            SELECT id,'failed',false,false,false FROM added), fixes AS (
            INSERT INTO radio.position(event_id,t,geog,format)
            SELECT id,t,geog,format FROM added CROSS JOIN (SELECT geog,format FROM radio.position LIMIT 1) p)
        INSERT INTO radio.conversation_members(conversation,ordinal,call)
            SELECT (SELECT id FROM radio.conversations LIMIT 1),row_number() OVER ()+100,id FROM added""")
    pg.execute("""UPDATE radio.conversation_members SET copy_of=(SELECT min(call) FROM radio.conversation_members)
        WHERE ordinal=101""")
    pg.execute("ANALYSE radio.position; ANALYSE radio.conversation_members")
    pg.execute("ANALYSE radio.hot_event" if monthly else "ANALYSE radio.event")
    probes = [
        (
            "SELECT call FROM radio.conversation_members WHERE copy_of=(SELECT min(event_id) FROM radio.call)",
            "conversation_members",
        ),
        ("SELECT t FROM radio.position ORDER BY t DESC LIMIT 1", "position"),
        (
            "SELECT id FROM radio.event WHERE uid=left(encode(sha256(int8send(42)),'hex'),32)::uuid",
            "hot_event" if monthly else "event",
        ),
    ]
    if monthly:
        pg.execute("""WITH source AS (SELECT * FROM radio.frame ORDER BY t DESC LIMIT 1)
            INSERT INTO radio.event(t,freq_hz,uid,event_key_bytes,recording_id,protocol_id,
                                    decoder_id,kind,checked)
            SELECT t,freq_hz,left(encode(k,'hex'),32)::uuid,k,recording_id,
                protocol_id,decoder_id,kind,checked FROM source,
                (SELECT sha256(int8send(i)) k FROM generate_series(3001,6000) i) keys""")
        pg.execute("ANALYSE radio.frame")
        probes.append(
            (
                "SELECT id FROM radio.event WHERE uid=left(encode(sha256(int8send(4000)),'hex'),32)::uuid",
                "frame_202501",
            )
        )
    for query, table in probes:
        [[plan]] = pg.execute(("EXPLAIN (ANALYSE, FORMAT JSON) " + query).encode())
        nodes = [plan[0]["Plan"]]
        for node in nodes:
            nodes.extend(node.get("Plans", []))
        assert any(
            node.get("Relation Name") == table
            and "Index" in node["Node Type"]
            and node["Actual Rows"]
            for node in nodes
        ), plan


@pytest.mark.parametrize("monthly", [False, True], ids=["sync", "monthly"])
@pytest.mark.parametrize("upgrade", [False, True], ids=["fresh", "upgrade"])
def test_lookup_indexes(postgres, tmp_path, monkeypatch, monthly, upgrade):
    pg, _ = postgres
    initialise = replica.initialise if monthly else listen_search.initialise
    if monthly:
        pg.execute(leases.SCHEMA, prepare=False)
    if upgrade:
        prior = shutil.copytree(
            migrate._FOLDER,
            tmp_path / "prior",
            ignore=shutil.ignore_patterns("0099_lookup-indexes.sql"),
        )
        with monkeypatch.context() as patch:
            patch.setattr(migrate, "_FOLDER", prior)
            listen_search.initialise(pg)
            if monthly:
                replica._dedicated(pg)
                evidence.migrate(pg)
                pg.execute("CALL radio.install_monthly()")
            else:
                pg.execute(listen_search._sql("indexes"), prepare=False)
            trunked.fill(pg, tmp_path, replica=monthly)
            listen_conversations.rebuild(pg, replica=True)
            pg.execute("DROP INDEX IF EXISTS radio.conversation_member_copy")
        initialise(pg)
    else:
        initialise(pg)
        trunked.fill(pg, tmp_path, replica=monthly)
        if monthly:
            listen_conversations.rebuild(pg, replica=True)
    indexes = _indexes(pg)
    for table, columns in (("position", ("t",)), ("conversation_members", ("copy_of",))):
        assert [row[4] for row in indexes if row[0] == table and row[4] == columns] == [columns], (
            f"missing or duplicate {table} lookup"
        )
    for table in ("hot_event", "frame", "archived_fact") if monthly else ("event",):
        found = [row[2:] for row in indexes if row[0] == table and "uid" in row[4]]
        expected = [(table in ("event", "hot_event"), 2 if monthly else 1, ("uid", "recording_id"))]
        if table == "frame":
            # Keep the original duplicate probe efficient on a fresh partition.
            expected.append((False, 2, ("recording_id", "uid")))
        assert sorted(found) == sorted(expected), table
        assert any(row[0] == table and row[4][:1] == ("recording_id",) for row in indexes)
    initialise(pg)
    listen_conversations.rebuild(pg, replica=True)
    assert _indexes(pg) == indexes
    _plans(pg, monthly)
    # Same UID in a different recording is legal only on the dedicated copy.
    duplicate = """INSERT INTO radio.event(t,freq_hz,uid,event_key_bytes,recording_id,protocol_id,decoder_id,kind,checked)
        SELECT t,freq_hz,uid,event_key_bytes,(SELECT id FROM radio.recording WHERE id<>e.recording_id LIMIT 1),
            protocol_id,decoder_id,kind,checked FROM radio.event e WHERE kind='call' ORDER BY id LIMIT 1"""
    if monthly:
        pg.execute(duplicate)
    with pytest.raises(psycopg.errors.UniqueViolation), pg.transaction():
        pg.execute(duplicate)
