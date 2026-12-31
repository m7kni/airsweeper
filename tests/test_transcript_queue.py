"""Invented calls in the private search replica, with no speech service or files."""

import select

import psycopg
import pytest

from airsweeper import listen_conversations, listen_search, listen_store
from airsweeper.harvest import leases, replica
from airsweeper.listen import transcript_queue as queue
from airsweeper.viewer import migrate
from tests.viewer.data import AUDIO, Recording, calls

pytest_plugins = ["tests.test_listen_search"]

GENERAL = "cohere-transcribe-2"
AIR = "atc-whisper"


def _load(pg, folder, made):
    path = folder / f"{made.name}.db"
    with listen_store.run(path, {}) as (db, run):
        listen_store.insert(db, run, AUDIO, made.rows, made.source)
    listen_search.sync(pg, path)


def _copy(pg, folder, name, second):
    made = Recording(name, f"EX-{name}", calls.DAY, calls.CHANNEL)
    made.add("calls", "dmr", **calls.lamp(second, name, source="EX-301"))
    _load(pg, folder, made)


def test_copies_join_search_and_follow_viewer_decisions(postgres, tmp_path):
    pg, _ = postgres
    listen_search.initialise(pg)
    _copy(pg, tmp_path, "first", 10)
    _copy(pg, tmp_path, "other", 10.05)
    with pg.transaction():
        migrate.apply(pg, "edit", {"0038_choices"})
    [initial] = queue.pending(pg, GENERAL, 10)
    refs = pg.execute("""SELECT e.event_key||r.uid::text FROM event e JOIN recording r
        ON r.id=e.recording_id ORDER BY 1""").fetchall()
    members = [ref for (ref,) in refs]
    preferred = next(ref for ref in members if not ref.startswith(initial.key))
    pg.execute("INSERT INTO viewer.reception_choice VALUES(%s,%s)", (members, preferred))
    assert not queue.save(pg, initial, "v1", "stale", [], None)
    [job] = queue.pending(pg, GENERAL, 10)
    assert job.key == preferred[:64] and job.recording == preferred[64:].replace("-", "")
    segment = {"start": 0, "end": 1, "text": "lantern", "confidence": 0.5}
    assert queue.save(pg, job, "v1", "lantern", [segment], None)
    assert queue.count(pg) == (1, 0, 0)
    assert (
        pg.execute("""SELECT t.event_key,t.settings->>'copy_of',t.score
        FROM transcript t JOIN event e USING(event_key) JOIN document d ON d.event_id=e.id
        WHERE d.part='transcript' AND d.text @@@ 'lantern' ORDER BY 2 NULLS FIRST""").fetchall()
        == [
            (job.key, None, 0.5),
            (initial.key, job.key, 0.5),
        ]
    )
    [check] = queue.pending(pg, GENERAL, 1, check=True)
    assert check.reference == "lantern" and check.key == job.key and not check.reuse
    pg.execute("UPDATE viewer.reception_choice SET preferred=NULL")
    assert queue.count(pg) == (1, 1, 0)
    [separate] = queue.pending(pg, GENERAL, 10)
    assert separate.key == initial.key and not separate.reuse
    assert queue.save(pg, separate, "v2", None, [], None)
    assert queue.count(pg) == (2, 0, 0)
    assert pg.execute(
        "SELECT event_key,text FROM call_transcript WHERE state='no speech'"
    ).fetchall() == [(initial.key, None)]
    assert pg.execute("SELECT count(*) FROM document WHERE part='transcript'").fetchone() == (1,)


def test_older_reading_supplies_later_copies_without_inference(postgres, tmp_path):
    pg, _ = postgres
    listen_search.initialise(pg)
    _copy(pg, tmp_path, "first", 10)
    pg.execute(
        """INSERT INTO transcript(event_key,model,version,state,text,attempts,priority,settings,
        run_started,source,digest) SELECT event_key,%s,'prior','done','prior words',1,1,'{}',
        now(),'legacy','prior-digest' FROM event""",
        (GENERAL,),
    )
    assert queue.pending(pg, GENERAL, 1) == []
    _copy(pg, tmp_path, "other", 10.05)
    # The harvest imports the recording before the next conversation refresh.
    pg.execute("DELETE FROM conversation_members WHERE call=(SELECT max(id) FROM event)")
    assert not queue.pending(pg, GENERAL, 1)
    listen_conversations.rebuild(pg, replica=True)
    [job] = queue.pending(pg, GENERAL, 1)
    assert job.reuse and queue.count(pg) == (0, 1, 0)
    assert queue.save(pg, job, "", None, [], None)
    assert queue.pending(pg, GENERAL, 1) == []
    assert pg.execute("""SELECT source,version,text,settings->>'copy_of' FROM transcript
        ORDER BY source""").fetchall() == [
        ("legacy", "prior", "prior words", None),
        ("openvino", "prior", "prior words", job.key),
    ]
    pg.execute(
        'UPDATE event SET fields=\'{"decoded":{"protected":true}}\' WHERE id=%s', (job.event,)
    )
    assert queue.count(pg) == (0, 0, 0)
    assert queue.pending(pg, GENERAL, 1, check=True) == []


def test_rolling_model_register_preserves_intel_route(postgres):
    pg, _ = postgres
    listen_search.initialise(pg)
    # The earlier Intel worker stored its version in columns, not settings.
    pg.execute("""INSERT INTO transcript_model VALUES
        ('cohere-transcribe-2','previous',NULL,'{}',now(),'openvino'),
        ('atc-whisper','previous',NULL,'{}',now(),'openvino')""")

    def routes():
        return pg.execute("""SELECT model,version FROM transcript_model
            WHERE source='openvino' ORDER BY model""").fetchall()

    queue.register(pg, "cuda", backend="nvidia")
    assert routes() == [(AIR, "previous"), (GENERAL, "previous")], "Intel route lost on upgrade"
    queue.register(pg, "current")
    queue.register(pg, "cuda-next", backend="nvidia")
    assert routes() == [(AIR, "current"), (GENERAL, "current")]
    assert pg.execute("SELECT model,settings FROM transcript_model ORDER BY model").fetchall() == [
        (AIR, {"openvino": "current"}),
        (GENERAL, {"openvino": "current", "nvidia": "cuda-next"}),
    ]


def test_routes_only_clear_audio_and_rechecks_replacements(postgres, tmp_path):
    pg, _ = postgres
    listen_search.initialise(pg)
    made = Recording("routes", "EX-test", calls.DAY, calls.CHANNEL)
    for i, protocol in enumerate(("airband-am", "military-am", "p25", "broadcast-fm")):
        made.add("calls", protocol, 10 * i, status="audio", file=f"test-{i}.mp3", seconds=3)
    _load(pg, tmp_path, made)
    pg.execute("""INSERT INTO transcript_model VALUES
        ('cohere-transcribe-2','legacy',NULL,'{}',now(),'legacy')""")
    queue.register(pg, "v1")
    assert pg.execute("""SELECT p.name,v.model FROM call_transcript v JOIN event e ON e.id=v.event_id
        JOIN protocol p ON p.id=e.protocol_id WHERE v.state='waiting' ORDER BY 1""").fetchall() == [
        ("airband-am", AIR),
        ("military-am", AIR),
        ("p25", GENERAL),
    ]
    [job] = queue.pending(pg, GENERAL, 2)
    assert job.protocol == "p25" and queue.count(pg) == (0, 3, 0)
    air = queue.pending(pg, AIR, 2)
    assert {j.protocol for j in air} == {"airband-am", "military-am"}
    pg.execute("UPDATE event SET encrypted=true WHERE id=%s", (air[0].event,))
    pg.execute("UPDATE call SET status='encrypted-skip' WHERE event_id=%s", (air[1].event,))
    assert not queue.save(pg, air[0], "v1", "stale", [], None)
    assert queue.pending(pg, AIR, 2) == []
    pg.execute("UPDATE call SET mp3='new.mp3' WHERE event_id=%s", (job.event,))
    assert not queue.save(pg, job, "v1", "outdated", [], None)
    assert pg.execute("SELECT count(*) FROM transcript").fetchone() == (0,)
    for _ in range(3):
        [retry] = queue.pending(pg, GENERAL, 1)
        assert queue.save(pg, retry, "v1", None, [], "timeout")
        assert not queue.save(pg, retry, "v1", None, [], "timeout")
    assert queue.count(pg) == (0, 0, 1) and not queue.pending(pg, GENERAL, 1)
    pg.execute("UPDATE call SET mp3='replacement.mp3' WHERE event_id=%s", (job.event,))
    [replacement] = queue.pending(pg, GENERAL, 1)
    assert queue.save(pg, replacement, "v2", "updated", [], None)
    assert pg.execute("SELECT state,text,attempts FROM transcript").fetchall() == [
        ("done", "updated", 1)
    ]
    pg.execute("UPDATE call SET mp3='later.mp3' WHERE event_id=%s", (job.event,))
    assert queue.count(pg) == (0, 1, 0)


def test_stalled_session_loses_whole_group_and_cannot_save_late(postgres, tmp_path):
    pg, dsn = postgres
    listen_search.initialise(pg)
    _copy(pg, tmp_path, "first", 10)
    _copy(pg, tmp_path, "other", 10.05)
    [job] = queue.pending(pg, GENERAL, 2)
    with psycopg.connect(dsn.read_text(), autocommit=True) as stalled:
        stalled.execute("SET search_path=radio,public")
        with queue.claim(stalled, job, 2) as first:
            assert first
            with queue.claim(pg, job, 5) as second:
                assert not second
            # A disconnected or stopped worker cannot renew an idle session.
            assert select.select([stalled], [], [], 10)[0]
            with queue.claim(pg, job, 5) as replacement:
                assert replacement
                assert queue.save(pg, job, "new", "current", [], None, backend="nvidia")
            with pytest.raises(psycopg.OperationalError):
                queue.save(stalled, job, "late", "obsolete", [], None)
    assert queue.count(pg) == (1, 0, 0)
    assert pg.execute("SELECT version,source,text FROM transcript").fetchall() == [
        ("new", "nvidia", "current"),
        ("new", "nvidia", "current"),
    ]


def test_queue_never_reads_the_frames(postgres):
    """A join by id alone makes PostgreSQL read every frame, which takes minutes on a large copy."""
    pg, _ = postgres
    pg.execute(leases.SCHEMA, prepare=False)
    replica.initialise(pg)
    with pg.transaction():
        for group in migrate.SCHEMAS:
            migrate.apply(pg, group)
    pg.execute(
        """SET search_path=radio,public;
        INSERT INTO protocol(name,family) VALUES ('example','example');
        INSERT INTO decoder(name,version) VALUES ('example','1');
        INSERT INTO recording(uid,path,radio,start,seconds,centre_hz,rate)
        VALUES (md5('example')::uuid,'/invented/1','EX','2025-01-01Z',60,400000000,2400000);
        INSERT INTO event(t,sample_start,freq_hz,uid,event_key_bytes,recording_id,
                          bandwidth_hz,protocol_id,decoder_id,kind,checked,encrypted)
        SELECT '2025-01-01Z',i,400000000,left(k,32)::uuid,decode(k,'hex'),1,12500,1,1,
            'frame','passed',false
        FROM (SELECT i,encode(sha256(int8send(i)),'hex') k FROM generate_series(1,100) i) a;""",
        prepare=False,
    )
    assert pg.execute("SELECT count(*) FROM frame").fetchone() == (100,)
    plans = []

    class Explained:
        def execute(self, sql, params=None):
            if params is not None:
                plans.extend(line for (line,) in pg.execute(f"EXPLAIN {sql}", params))
            return pg.execute(sql, params)

    queue.count(Explained())
    queue.pending(Explained(), GENERAL, 10)
    assert any("hot_event" in line for line in plans)
    assert not [line for line in plans if " on frame" in line]
    # Comparing each reading with every other is quadratic, so finding a copy's source must hash.
    assert not [line for line in plans if "CTE Scan on held s" in line]
    assert any("hashed SubPlan" in line for line in plans)
    # Each chosen job is looked up by id; the planner must not read every call again for it.
    assert any(
        "Index Cond: (id = w" in line or "Index Cond: (hot_event.id = w" in line for line in plans
    )
