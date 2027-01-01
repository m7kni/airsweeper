"""Load everything a sealed recording holds, and top up recordings an older release loaded."""

import hashlib
import json
import shutil
import sqlite3
from contextlib import closing
from copy import deepcopy
from pathlib import Path

import pytest

from airsweeper import listen_automatic, listen_store
from airsweeper.harvest import (
    bundles,
    cluster,
    leases,
    mark_copies,
    recording,
    replica,
    transcripts,
)
from tests.test_harvest_cluster import example

pytest_plugins = ["tests.test_listen_search"]
pytestmark = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="requires the real MP3 encoder")

TABLES = (
    "burst",
    "reading",
    "reading_minute",
    "channel_level",
    "recording_activity",
    "burst_activity",
)
# protocol, start in samples, seconds, snr, symbol rate, timing
MADE_UP = (
    ("unknown", 1000, 0.02, 2.0, None, "energy"),
    ("unknown", 9000, 0.03, 3.0, None, "energy"),
    ("unknown", 20000, 1.0, 1.0, None, "window"),
    ("unknown", 30000, 0.04, 22.0, None, "energy"),
    ("unknown", 40000, 0.05, 4.0, 4800.0, "energy"),
    ("made-up", 50000, 0.06, 5.0, None, "window"),
)


def fill(folder):
    """Replace the reader's own fallback rows with one of each kind, and add a checked frame."""
    with closing(sqlite3.connect(folder / "harvest.db")) as db, db:
        db.execute("DELETE FROM observations")
        [(run, start)] = db.execute("SELECT run,utc FROM calls")
        for i, (protocol, at, seconds, snr, rate, timing) in enumerate(MADE_UP):
            fields = {
                "decoder": "observe",
                "decoder_version": "build-a",
                "snr_db": snr,
                "timing": timing,
                "occupied_hz": 7000.0,
                "duration_s": seconds,
                "utc": start,
                "station": "extra" if protocol == "made-up" else None,
            }
            db.execute(
                """INSERT INTO observations(event_key,run,recording,sample_offset,utc,frequency_hz,protocol,
                width_hz,duration_s,level_db,modulation,symbol_rate,deviation_hz,group_id,fields)
                VALUES(?,?,1,?,?,200000000,?,15000,?,-40,'am,fsk',?,900,'200000000:15000:2',?)""",
                (
                    hashlib.sha256(bytes([i])).hexdigest(),
                    run,
                    at,
                    start,
                    protocol,
                    seconds,
                    rate,
                    json.dumps(fields),
                ),
            )
        fields = {
            "decoder": "packet",
            "decoder_version": "build-b",
            "utc": start,
            "snr_db": 12.0,
            "passed": True,
            "decoded": {"frame_hex": "00ff", "colour": 3},
        }
        db.execute(
            """INSERT INTO messages(event_key,run,recording,utc,frequency_hz,protocol,passed,snr,
            encrypted,fields,raw,decoder,version) VALUES(?,?,1,?,200000000,'made-up',1,12,0,?,x'00ff','packet','build-b')""",
            ("f" * 64, run, start, json.dumps(fields)),
        )
    (folder / "manifest.json").unlink()
    bundles.seal(folder)


@pytest.fixture
def finished(postgres, tmp_path):
    """Two completed recordings, ready to load through the operator command."""
    pg, dsn = postgres
    entries = [example(tmp_path, n) for n in (3, 4)]
    plan = tmp_path / "plan"
    plan.write_text("".join(json.dumps(row) + "\n" for row in entries))
    cfg = {
        "node": "test",
        "plan": str(plan),
        "release": "one",
        "dsn_file": str(dsn),
        "spool": str(tmp_path / "spool"),
        "results": str(tmp_path / "results"),
        "workers": 1,
        "threads": 2,
        "budget_mib": 1024,
        "copy_slots": 1,
        "floor_bytes": 0,
        "result_floor_bytes": 0,
        "lease_seconds": 60,
    }
    settings = tmp_path / "settings"
    settings.write_text(json.dumps(cfg))
    key, _ = leases.read_plan(plan, "one")
    leases.seed(pg, key, entries, {})
    leases.control(pg, key, "", "resume")
    folders = []
    for entry in entries:
        lease = leases.claim(pg, key, cfg, [])
        assert lease is not None
        folder = Path(cfg["results"]) / key / str(lease.ordinal) / str(lease.attempt)
        folder.parent.mkdir(parents=True)
        recording.record({"release": "one"}, entry, folder, folder)
        fill(folder)
        digest = bundles.sha(folder / "manifest.json")
        assert leases.finish(pg, key, "test", lease.ordinal, lease.attempt, digest=digest)
        folders.append(folder)
    return pg, lambda *args: cluster.command([str(settings), *args]), folders


def rows(pg, query):
    return pg.execute(query).fetchall()


def snapshot(pg):
    """Everything that must be the same however a recording came to be complete."""
    return {
        "events": rows(pg, "SELECT event_key,recording_id,kind FROM radio.event ORDER BY 1,2"),
        "hours": rows(pg, "SELECT * FROM radio.activity_hour ORDER BY 1,2,3,4"),
        **{table: rows(pg, f"SELECT count(*) FROM radio.{table}") for table in TABLES},
    }


def older_release(pg):
    """The database as the previous release leaves it: calls and messages only."""
    pg.execute("DELETE FROM radio.event WHERE kind='signal'")
    pg.execute("DELETE FROM radio.activity_hour")
    pg.execute("DROP TRIGGER harvest_source_replaced ON radio.harvest_source")
    pg.execute("DROP FUNCTION radio.harvest_source_replaced")
    pg.execute("ALTER TABLE radio.harvest_source DROP COLUMN loader")
    pg.execute(
        "ALTER TABLE radio.signal_shape DROP evidence, DROP occupied_hz, DROP line_hz, DROP layout"
    )
    for table in (*reversed(TABLES), "metadata_range", "modulation"):
        pg.execute(f"DROP TABLE radio.{table}")


def test_mobile_transmitters_reach_search(postgres, tmp_path):
    from airsweeper import listen_search
    from tests.test_harvest_mobile import RATE, capture, run

    pg, _ = postgres
    row = run(capture(tmp_path, "nr", 0), "nr", width=RATE, offset=0)
    listen_search.initialise(pg)
    listen_search.sync(pg, tmp_path / "results" / "harvest.db")
    [(kind, fields)] = pg.execute("SELECT kind, fields FROM radio.event")
    assert kind == "signal"
    assert fields["facts"]["transmitters"] == row["facts"]["transmitters"]
    assert fields["facts"]["transmitters"][0]["pci"] == 613
    assert not pg.execute("SELECT 1 FROM radio.event_party").fetchone()


def test_whole_recording_loads(finished):
    pg, act, folders = finished
    act("load")
    assert rows(
        pg,
        """SELECT s.evidence,p.name,e.snr_db,s.symbol_rate,s.occupied_hz,e.fields->>'station',s.detail
        FROM radio.event e JOIN radio.signal_shape s ON s.event_id=e.id
        JOIN radio.protocol p ON p.id=e.protocol_id WHERE e.recording_id=1 ORDER BY sample_start""",
    ) == [
        ("strong", "unknown", 22, None, 7000, None, None),
        ("structured", "unknown", 4, 4800, 7000, None, None),
        ("named", "made-up", 5, None, 7000, "extra", None),
    ]
    assert rows(
        pg,
        """SELECT b.sample_start,b.empty,b.snr_db,b.levels,m.name,d.name,d.version FROM radio.burst b
        JOIN radio.modulation m ON m.id=b.modulation_id JOIN radio.decoder d ON d.id=b.decoder_id
        WHERE recording_id=1 ORDER BY 1""",
    ) == [
        (1000, False, 2, 2, "am,fsk", "observe", "build-a"),
        (9000, False, 3, 2, "am,fsk", "observe", "build-a"),
        (20000, True, 1, 2, "am,fsk", "observe", "build-a"),
    ]
    # A value with a column of its own is not stored again. A call keeps its fields for grouping.
    assert rows(pg, "SELECT DISTINCT fields,raw FROM radio.event WHERE kind='frame'") == [
        ({"decoded": {"colour": 3}}, b"\x00\xff")
    ]
    assert rows(pg, "SELECT count(*) FROM radio.event WHERE kind='call' AND fields ? 'utc'") == [
        (2,)
    ]
    with bundles.immutable(folders[0] / "harvest.db") as db:
        for table, source in (("reading", "work"), ("reading_minute", "result")):
            [(expected,)] = db.execute(f"SELECT count(*) FROM {source}")
            assert expected
            assert rows(pg, f"SELECT count(*) FROM radio.{table} WHERE recording_id=1") == [
                (expected,)
            ]
        points = db.execute("SELECT count(*) FROM intervals").fetchall()
    assert (
        rows(
            pg,
            "SELECT sum(cardinality(noise))::int FROM radio.channel_level WHERE recording_id=1",
        )
        == points
    )
    [(setup,)] = rows(pg, "SELECT setup FROM radio.recording WHERE id=1")
    assert setup["capture"]["rate_hz"] == 48000 and setup["arithmetic"]
    # Hourly totals are right at once, and a final check of every sealed store agrees.
    hourly = "SELECT hour,protocol_id,freq_mhz,kind,events,round(seconds::numeric,3) FROM radio.activity_hour ORDER BY 1,2,3,4"
    counted = rows(pg, hourly)
    scanned = """SELECT date_trunc('hour',t),protocol_id,(freq_hz/1000000)::smallint,kind,count(*)::int,
        round(coalesce(sum(seconds::float8),0)::numeric,3) FROM radio.event GROUP BY 1,2,3,4 ORDER BY 1,2,3,4"""
    assert counted and counted == rows(pg, scanned)
    act("finalise")
    assert rows(pg, hourly) == counted


def reseal(pg, folder):
    """Accept a result again after a test has changed it."""
    (folder / "manifest.json").unlink()
    bundles.seal(folder)
    digest = bundles.sha(folder / "manifest.json")
    pg.execute("UPDATE radio.harvest_job SET digest=%s WHERE ordinal=1", (digest,))
    return digest


def test_source_totals(finished):
    """One source row can stand for several windows, and a replay must not count them again."""
    pg, act, folders = finished
    with closing(sqlite3.connect(folders[0] / "harvest.db")) as db, db:
        [work] = db.execute("SELECT path,hz,width,decoder FROM work LIMIT 1").fetchall()
        match = "path=? AND hz=? AND width=? AND decoder=?"
        db.execute(f"DELETE FROM result WHERE {match}", work)
        db.executemany(
            "INSERT INTO result VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            [
                (*work, 0, "found", 1, 15, 12.5, "decoded", "made-up", 6, 4),
                (*work, 1, "skipped", 0, 0, -100, "unknown", "", 0, 0),
            ],
        )
        db.executemany(
            "INSERT INTO amateur_rejections VALUES(?,?,?,?,?,?,'made-up',?,?)",
            [
                (*work, 0, 0, "short", 3),
                (*work, 0, 0, "faint", 2),
                (*work, 1, 0, "short", 2),
                (*work, 1, 1, "short", 5),
            ],
        )
        db.executemany(
            "INSERT INTO packet_checks VALUES(?,?,?,?,?,?,?,?,?)",
            [(*work, 0, 0, 6, 2, 4), (*work, 0, 1, 9, 3, 7)],
        )
        db.execute(
            """INSERT INTO intervals SELECT path,hz,width,sample_offset+7,meta,
            json_set(cut,'$.noise',0.5,'$.mean',2.5,'$.peak',4.5) FROM intervals LIMIT 1"""
        )
        points = db.execute("SELECT count(*) FROM intervals").fetchone()
    reseal(pg, folders[0])
    act("load")
    [(decoder,)] = rows(pg, "SELECT decoder_id FROM radio.reading WHERE refused>0")
    assert rows(pg, "SELECT sum(refused)::int FROM radio.reading") == [(7,)]
    assert rows(
        pg,
        f"""SELECT minute,state,sampled,visits,peak_db,checked_words,frames,passed,failed
        FROM radio.reading_minute WHERE recording_id=1 AND decoder_id={decoder} ORDER BY 1""",
    ) == [
        (0, "found", True, 15, 12.5, 6, 4, 6, 2),
        (1, "skipped", False, 0, None, 0, 0, None, None),
    ]
    levels = "FROM radio.channel_level WHERE recording_id=1"
    assert rows(pg, f"SELECT sum(cardinality(noise))::int {levels}") == [points]
    assert (0.5, 2.5, 4.5) in rows(pg, f"SELECT unnest(noise),unnest(mean),unnest(peak) {levels}")
    # The empty window lasted a second, which is not time on the air.
    assert rows(
        pg,
        "SELECT bursts,empty,round(seconds::numeric,3)::float8,best_snr_db FROM radio.burst_activity WHERE recording_id=1",
    ) == [(2, 1, 0.05, 3)]


def test_only_sealed_checks_load(finished):
    pg, act, folders = finished
    checks = folders[0] / "checks"
    (checks / "one.json").write_text('{"gate": "sealed"}')
    digest = reseal(pg, folders[0])
    (checks / "late.json").write_text('{"gate": "late"}')
    (folders[1] / "checks/late.json").write_text("not json")
    act("load")
    assert rows(pg, "SELECT ordinal FROM radio.harvest_job WHERE loaded IS NULL") == []
    assert rows(pg, "SELECT setup->'checks' FROM radio.recording ORDER BY id") == [
        ([{"gate": "sealed"}],),
        (None,),
    ]
    # The bytes parsed are the bytes checked, even if a file changes after the first check.
    (checks / "one.json").write_text('{"gate": "changed"}')
    with pytest.raises(leases.PlanError, match="attachment changed"):
        replica.sidecars([(folders[0], digest)])
    (folders[0] / "manifest.json").write_text('{"files": {}, "arithmetic": {}}')
    with pytest.raises(leases.PlanError, match="manifest changed"):
        replica.sidecars([(folders[0], digest)])


def test_topup_keeps_existing_rows(finished, capsys):
    pg, act, folders = finished
    act("load")
    complete = snapshot(pg)
    older_release(pg)
    pg.execute("""INSERT INTO radio.document(event_id,part,t,freq_hz,protocol_id,text,text_hash)
        SELECT id,'transcript',t,freq_hz,protocol_id,'made up words',uid FROM radio.event
        WHERE kind='call'""")
    kept = rows(pg, "SELECT id,event_key FROM radio.event ORDER BY id")
    loaded = rows(pg, "SELECT ordinal,loaded FROM radio.harvest_job ORDER BY 1")
    # One unreadable result neither stops the others nor loses what it already had.
    manifest = folders[1] / "manifest.json"
    good = manifest.read_bytes()
    manifest.write_text("{}")
    capsys.readouterr()
    act("load")
    assert "loaded 0 failed 1\ntopped up 1\n" in capsys.readouterr().out
    assert rows(pg, "SELECT loader FROM radio.harvest_source ORDER BY recording_id") == [(2,), (1,)]
    assert rows(pg, "SELECT ordinal,loaded FROM radio.harvest_job ORDER BY 1") == loaded
    with pytest.raises(leases.PlanError):
        act("finalise")
    manifest.write_bytes(good)
    act("load")
    assert snapshot(pg) == complete
    assert rows(pg, "SELECT id,event_key FROM radio.event WHERE kind<>'signal' ORDER BY id") == kept
    assert rows(pg, "SELECT count(*) FROM radio.document WHERE part='transcript'") == [(2,)]
    assert rows(pg, "SELECT count(*) FROM radio.harvest_job WHERE load_error IS NOT NULL") == [(0,)]
    ids = rows(pg, "SELECT id FROM radio.event ORDER BY id")
    act("load")
    assert rows(pg, "SELECT id FROM radio.event ORDER BY id") == ids


def test_older_release_beside_it(finished):
    """The previous release replaces a recording with these statements and knows nothing of the rest."""
    pg, act, _ = finished
    act("load")
    complete = snapshot(pg)
    pg.execute("""UPDATE radio.harvest_source SET digest=digest WHERE recording_id=1""")
    pg.execute("DELETE FROM radio.event WHERE recording_id=1 AND kind='signal'")
    # Its finalise fills the hourly table by position.
    pg.execute("""DELETE FROM radio.activity_hour; INSERT INTO radio.activity_hour
        SELECT date_trunc('hour',t),protocol_id,(freq_hz/1000000)::smallint,kind,count(*),
        coalesce(sum(seconds),0) FROM radio.event GROUP BY 1,2,3,4""")
    act("load")
    assert snapshot(pg) == complete


def test_monthly_burst_index_recovery(finished):
    pg, act, _ = finished
    act("load")
    pg.execute("DROP INDEX radio.burst_page")
    act("indexes")
    act("indexes")
    index, parts, attached = pg.execute(
        """SELECT indisvalid,
        (SELECT count(*) FROM pg_inherits WHERE inhparent='radio.burst'::regclass),
        (SELECT count(*) FROM pg_inherits WHERE inhparent='radio.burst_page'::regclass)
        FROM pg_index WHERE indexrelid='radio.burst_page'::regclass"""
    ).fetchone()
    assert index and parts == attached > 0


def test_indexes_rebuild_after_interruption(finished):
    pg, act, _ = finished
    act("load")
    pg.execute("DROP INDEX radio.event_strong")
    pg.execute(
        "UPDATE pg_index SET indisvalid=false WHERE indexrelid='radio.event_calls'::regclass"
    )
    act("indexes")
    assert rows(
        pg,
        """SELECT relname FROM pg_index JOIN pg_class ON oid=indexrelid WHERE indisvalid
        AND relname IN ('event_calls','event_messages','event_signals','event_encrypted','event_strong')
        ORDER BY 1""",
    ) == [
        ("event_calls",),
        ("event_encrypted",),
        ("event_messages",),
        ("event_signals",),
        ("event_strong",),
    ]


READINGS = """SELECT e.fields->>'made_up',t.model,t.version,t.state,t.text,t.reason
    FROM radio.call_transcript t JOIN radio.event e ON e.id=t.event_id
    WHERE e.fields ? 'made_up' ORDER BY 1,2"""
JOINED = """SELECT e.fields->>'made_up',d.text FROM radio.document d JOIN radio.event e ON e.id=d.event_id
    WHERE d.part='transcript' ORDER BY 1"""


@pytest.fixture
def spoken(finished, tmp_path):
    """Six more calls in the first recording, and a separate live store with two models' readings."""
    pg, act, folders = finished
    with closing(sqlite3.connect(folders[0] / "harvest.db")) as db, db:
        for name in ("both", "poor", "waiting", "secret", "silent", "other"):
            protocol = "'made-up-fm'" if name == "other" else "protocol"
            db.execute(
                f"""INSERT INTO calls(event_key,run,recording,utc,frequency_hz,protocol,status,seconds,
                encrypted,mp3,fields) SELECT ?,run,recording,utc,frequency_hz,{protocol},status,seconds,?,
                CASE WHEN ? THEN mp3 END,json_set(fields,'$.made_up',?) FROM calls WHERE id=1""",
                (
                    hashlib.sha256(name.encode()).hexdigest(),
                    name == "secret",
                    name not in ("secret", "silent"),
                    name,
                ),
            )
        columns = "event_key,utc,frequency_hz,protocol,status,seconds,encrypted,mp3,fields"
        calls = db.execute(
            f"SELECT {columns} FROM calls WHERE json_extract(fields,'$.made_up') NOT IN ('silent')"
        ).fetchall()
        [(protocol,)] = db.execute("SELECT protocol FROM calls WHERE id=1")
    reseal(pg, folders[0])
    config = {
        "python": "/made/up/python",
        "directory": "/made/up/weights",
        "version": "general-v1",
        "batch_size": 2,
        "airband": {
            "endpoint": "http://127.0.0.1:9/made-up",
            "model": "specialist",
            "version": "special-v1",
            "protocols": [protocol],
        },
    }
    path = tmp_path / "speech" / "speech.db"
    with listen_store.run(path, config, "transcribe") as (db, run), db:
        db.executescript(listen_automatic._SCHEMA)
        db.execute("INSERT INTO recordings(id,path) VALUES(1,'made up')")
        db.executemany(
            f"INSERT INTO calls({columns},run,recording) VALUES(?,?,?,?,?,?,0,?,?,{run},1)",
            [(*row[:6], "made-up.mp3", row[8]) for row in calls],
        )
        general, special = listen_automatic.Automatic.model, "specialist"
        for name, model, text, score, failure in (
            ("both", general, "orange boats", 0.2, None),
            ("both", special, "yellow boats", 0.9, None),
            ("poor", general, None, None, None),
            ("poor", special, None, None, "timeout"),
            # This copy missed that the call is encrypted.
            ("secret", general, "hidden words", 0.5, None),
            ("other", general, "nul\0 boats", 0.4, None),
        ):
            read(db, run, name, model, text, score, failure)

    def arrive():
        transcripts.command([str(tmp_path / "settings"), str(path)])

    return pg, act, folders, path, arrive


def read(db, run, name, model, text, score=None, failure=None, version=None):
    """Save one reading as the transcription service does."""
    general = model != "specialist"
    segments = [{"start": 0, "end": 1 if general else float("nan"), "text": text, "confidence": 1}]
    db.execute(
        """INSERT INTO automatic_transcripts SELECT id,?,?,?,?,?,'en',?,?,?,1 FROM calls
        WHERE json_extract(fields,'$.made_up')=?""",
        (
            model,
            version or ("general-v1" if general else "special-v1"),
            run,
            int(general),
            text,
            json.dumps(segments if text else []),
            score,
            failure,
            name,
        ),
    )


def test_transcripts_by_model(spoken, capsys):
    pg, act, _, path, arrive = spoken
    capsys.readouterr()
    arrive()  # before the recording itself
    assert capsys.readouterr().out == "read 6 written 6 withdrawn 0\n"
    assert rows(pg, READINGS) == []
    act("load")
    general, special = ("cohere-transcribe-2", "general-v1"), ("specialist", "special-v1")
    expected = [
        ("both", *general, "done", "orange boats", None),
        ("both", *special, "done", "yellow boats", None),
        ("other", *general, "done", "nul boats", None),
        ("poor", *general, "no speech", None, None),
        ("poor", *special, "failed", None, "timeout"),
        ("secret", *general, "not allowed", None, "encrypted"),
        ("secret", *special, "not allowed", None, "encrypted"),
        ("silent", *general, "not allowed", None, "no audio"),
        ("silent", *special, "not allowed", None, "no audio"),
        ("waiting", *general, "waiting", None, None),
        ("waiting", *special, "waiting", None, None),
    ]
    assert rows(pg, READINGS) == expected
    assert rows(pg, "SELECT count(*) FROM radio.transcript WHERE text LIKE 'hidden%'") == [(0,)]
    warning = "automatic, may contain mistakes\n"
    joined = [
        (
            "both",
            warning + "specialist (special-v1) yellow boats\n"
            "cohere-transcribe-2 (general-v1) orange boats",
        ),
        ("other", warning + "cohere-transcribe-2 (general-v1) nul boats"),
    ]
    assert rows(pg, JOINED) == joined
    for word, count in (("yellow", 1), ("orange", 1), ("boats", 2), ("hidden", 0)):
        assert rows(
            pg, f"SELECT count(*) FROM radio.document WHERE part='transcript' AND text @@@ '{word}'"
        ) == [(count,)]
    # Each reading keeps its own score, time and settings. Private paths and addresses stay behind.
    kept = rows(
        pg,
        """SELECT model,score::text,settings->'batch_size',settings->'protocols' IS NOT NULL,
        segments,run_started<=loaded FROM radio.transcript WHERE state='done' AND text<>'nul boats'
        ORDER BY model""",
    )
    assert [row[:4] for row in kept] == [
        ("cohere-transcribe-2", "0.2", 2, False),
        ("specialist", "0.9", None, True),
    ]
    assert kept[0][4][0]["end"] == 1 and kept[1][4] == [] and kept[0][5] and kept[1][5]
    stored = str(rows(pg, "SELECT t,m FROM radio.transcript t,radio.transcript_model m"))
    assert "made/up" not in stored and "127.0.0.1" not in stored

    # The same store again, renamed and with the service part way through a write, changes nothing.
    every = "SELECT ctid,xmin,* FROM radio.{} ORDER BY 1"
    tables = ("transcript", "transcript_model", "document", "event", "call")
    arrive()
    before = [rows(pg, every.format(table)) for table in tables]
    moved = path.rename(path.with_name("moved.db"))
    with closing(sqlite3.connect(moved, isolation_level=None)) as db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("DELETE FROM automatic_transcripts")
        capsys.readouterr()
        transcripts.command([str(path.parent.parent / "settings"), str(moved)])
        db.execute("ROLLBACK")
    assert capsys.readouterr().out.endswith("written 0 withdrawn 0\n")
    assert [rows(pg, every.format(table)) for table in tables] == before


def test_reloading_keeps_transcripts(spoken):
    pg, act, folders, _, arrive = spoken
    act("load")
    arrive()
    before = rows(pg, READINGS), rows(pg, JOINED), rows(pg, "SELECT * FROM radio.transcript")
    assert len(before[1]) == 2
    ids = rows(pg, "SELECT id FROM radio.event WHERE kind='call' ORDER BY id")
    (folders[0] / "checks/more.json").write_text("{}")
    reseal(pg, folders[0])
    pg.execute("UPDATE radio.harvest_job SET loaded=NULL WHERE ordinal=1")
    act("load")
    assert rows(pg, "SELECT load_error FROM radio.harvest_job WHERE ordinal=1") == [(None,)]
    assert rows(pg, "SELECT id FROM radio.event WHERE kind='call' ORDER BY id") != ids
    assert (
        rows(pg, READINGS),
        rows(pg, JOINED),
        rows(pg, "SELECT * FROM radio.transcript"),
    ) == before


def test_transcripts_follow_their_store(spoken, capsys):
    pg, act, _, path, arrive = spoken
    act("load")
    arrive()
    other = "SELECT ctid,xmin,* FROM radio.transcript WHERE model='specialist' ORDER BY 1"
    untouched = rows(pg, other)
    general = "cohere-transcribe-2"
    events = "SELECT ctid,xmin,* FROM radio.event ORDER BY 1"
    before = rows(pg, events)

    def change(version, *work):
        with listen_store.run(path, {}, "made-up") as (db, run), db:
            for item in work:
                item(db, run)
        capsys.readouterr()
        arrive()
        return capsys.readouterr().out.partition(" written ")[2].strip()

    def row(name):
        return [r[2:5] for r in rows(pg, READINGS) if r[:2] == (name, general)]

    # A newer version replaces its own row. A newer version that fails does not hide it.
    assert change(
        "v2", lambda db, run: read(db, run, "both", general, "green boats", 0.1, None, "general-v2")
    ) == ("1 withdrawn 0")
    assert row("both") == [("general-v2", "done", "green boats")]
    assert change(
        "v3", lambda db, run: read(db, run, "both", general, None, None, "timeout", "general-v3")
    ) == ("0 withdrawn 0")
    assert row("both") == [("general-v2", "done", "green boats")]
    assert rows(pg, other) == untouched
    # A score never decides the order or which text is kept.
    text = rows(pg, JOINED)
    assert change(
        "scores", lambda db, _: db.execute("UPDATE automatic_transcripts SET quality=1-quality")
    ).endswith("withdrawn 0")
    assert rows(pg, JOINED) == text
    # A call that left the store keeps its text. One whose audio changed or was hidden does not.
    named = "json_extract(fields,'$.made_up')"
    assert (
        change(
            "gone",
            lambda db, _: db.execute(f"DELETE FROM calls WHERE {named}='other'"),
            lambda db, _: db.execute(f"UPDATE calls SET mp3='new.mp3' WHERE {named}='both'"),
            lambda db, _: db.execute(f"UPDATE calls SET encrypted=1 WHERE {named}='poor'"),
        )
        == "0 withdrawn 4"
    )
    assert row("both") == [("general-v1", "waiting", None)]
    assert row("other") == [("general-v1", "done", "nul boats")]
    assert [name for name, _ in rows(pg, JOINED)] == ["other"]
    assert rows(pg, events) == before


def test_saved_text_gives_way_to_models(spoken):
    """An earlier release kept one joined text. It must not come back once the models' rows arrive."""
    pg, act, _, path, arrive = spoken
    act("load")
    key = hashlib.sha256(b"both").hexdigest()
    pg.execute(
        "INSERT INTO radio.harvest_transcript VALUES(%s,'stale words',gen_random_uuid())", (key,)
    )
    arrive()
    assert rows(pg, "SELECT count(*) FROM radio.harvest_transcript") == [(0,)]
    # An older release saves the joined text again when it replaces a recording.
    pg.execute(
        "INSERT INTO radio.harvest_transcript VALUES(%s,'stale words',gen_random_uuid())", (key,)
    )
    pg.execute("UPDATE radio.harvest_source SET digest='changed' WHERE recording_id=1")
    act("load")
    assert "stale" not in str(rows(pg, JOINED))
    with closing(listen_store._open(path)) as db, db:
        db.execute("DELETE FROM automatic_transcripts")
    arrive()
    pg.execute("UPDATE radio.harvest_source SET digest='changed' WHERE recording_id=1")
    pg.execute("UPDATE radio.harvest_job SET loaded=NULL WHERE ordinal=1")
    act("load")
    assert rows(pg, JOINED) == []


COPIES = """SELECT e.fields->>'made_up',e.encrypted,c.status,c.mp3 IS NOT NULL FROM radio.event e
    JOIN radio.call c ON c.event_id=e.id WHERE e.fields ? 'made_up' ORDER BY 1"""


@pytest.fixture
def heard_twice(finished, tmp_path):
    """One encrypted call that two more tunings hold as clear, and three calls that are others."""
    pg, act, folders = finished
    names = ("flagged", "near", "nearer", "other party", "other slot", "neighbour")
    with closing(sqlite3.connect(folders[0] / "harvest.db")) as db, db:
        for name in names:
            shift = {"near": 800, "nearer": 400, "neighbour": 12500}.get(name, 0)
            fields = {
                "made_up": name,
                "source": "11",
                "destination": "33" if name == "other party" else "22",
                "slot": 2 if name == "other slot" else 1,
            }
            secret = name == "flagged"
            db.execute(
                """INSERT INTO calls(event_key,run,recording,utc,frequency_hz,protocol,status,seconds,
                slot,source,destination,encrypted,mp3,fields) SELECT ?,run,recording,utc,frequency_hz+?,
                'dmr',?,seconds,?,?,?,?,CASE WHEN ? THEN mp3 END,json_patch(fields,?) FROM calls WHERE id=1""",
                (
                    hashlib.sha256(name.encode()).hexdigest(),
                    shift,
                    "encrypted-skip" if secret else "audio",
                    fields["slot"],
                    fields["source"],
                    fields["destination"],
                    secret,
                    not secret,
                    json.dumps(fields),
                ),
            )
    reseal(pg, folders[0])
    act("load")
    pg.execute(
        """INSERT INTO radio.transcript(event_key,model,version,state,text,attempts,priority,settings,
        run_started,source,digest) SELECT event_key,'made-up','1','done','words of '||(fields->>'made_up'),
        1,1,'{}',now(),'made-up','1' FROM radio.event WHERE fields ? 'made_up'"""
    )

    def correct(*args):
        mark_copies.command([str(tmp_path / "settings"), *args])

    return pg, act, folders, correct


def everything(pg):
    names = ("event", "call", "transcript", "document", "recording_activity", "activity_hour")
    # A table's JSON omits physical row stamps. The monthly event view exposes
    # these explicitly for replacement checks, but undo restores logical rows,
    # not the old transaction or tuple addresses. Compare the same fields here.
    return {
        name: rows(
            pg, f"SELECT to_jsonb(item_row) - 'ctid' - 'xmin' FROM radio.{name} item_row ORDER BY 1"
        )
        for name in names
    }


def reload(pg, act, folder):
    """Load the recording again, as after a release move."""
    with closing(sqlite3.connect(folder / "harvest.db")) as db, db:
        db.execute("UPDATE runs SET version=version||'+'")
    reseal(pg, folder)
    pg.execute("UPDATE radio.harvest_job SET loaded=NULL WHERE ordinal=1")
    act("load")


def test_confirm_loaded_clear_copy(heard_twice, capsys):
    pg, _, folders, correct = heard_twice
    # Two readings of a call also present on an encrypted tuning. Until that
    # correction runs, even a checked clear donor must not clear the other.
    pg.execute(
        """UPDATE radio.call SET colour=5 WHERE event_id IN
        (SELECT id FROM radio.event WHERE fields ? 'made_up')"""
    )
    pg.execute(
        """UPDATE radio.event SET fields=fields || jsonb_build_object('encrypted',
        CASE fields->>'made_up' WHEN 'near' THEN false WHEN 'flagged' THEN true END)
        WHERE fields ? 'made_up'"""
    )
    before = everything(pg)
    correct("--clear", "--apply")
    assert everything(pg) == before
    pg.execute("UPDATE radio.event SET freq_hz=freq_hz+25000 WHERE fields->>'made_up'='flagged'")
    before = everything(pg)
    files = {p: p.read_bytes() for p in (folders[0] / "audio").iterdir()}
    capsys.readouterr()
    correct("--clear")
    assert "dry run: recordings 1 calls 1 " in capsys.readouterr().out
    assert everything(pg) == before
    correct("--clear", "--apply")
    after = everything(pg)
    expected = deepcopy(before)
    [target] = [
        e["fields"] for (e,) in expected["event"] if (e["fields"] or {}).get("made_up") == "nearer"
    ]
    target.update(encrypted=False, privacy_evidence="stored clear copy")
    assert after == expected
    capsys.readouterr()
    correct("--clear", "--apply")
    assert "recordings 0 calls 0 " in capsys.readouterr().out
    assert everything(pg) == after
    correct("--clear", "--undo", "--apply")
    assert everything(pg) == before
    assert {p: p.read_bytes() for p in (folders[0] / "audio").iterdir()} == files


def test_copy_marks_required(heard_twice):
    pg, _, _, correct = heard_twice
    correct("--apply")
    before = rows(pg, COPIES)
    pg.execute("DROP TABLE radio.encrypted_copy")
    for args in ((), ("--undo",), ("--apply",), ("--clear", "--apply")):
        with pytest.raises(ValueError, match="copy marks"):
            correct(*args)
    assert rows(pg, COPIES) == before
    assert rows(pg, "SELECT to_regclass('radio.encrypted_copy')") == [(None,)]


def test_loaded_copies_of_an_encrypted_call(heard_twice, capsys):
    pg, act, folders, correct = heard_twice
    loaded = [
        ("flagged", True, "encrypted-skip", False),
        *((name, False, "audio", True) for name in ("near", "nearer", "neighbour")),
        *((name, False, "audio", True) for name in ("other party", "other slot")),
    ]
    marked = [
        (name, name in ("flagged", "near", "nearer"), status, audio)
        for name, _, status, audio in loaded
    ]
    # Marking changes publication, not the verified clear audio reference.
    marked = [(n, e, "encrypted-skip" if e else s, a) for n, e, s, a in marked]
    before = everything(pg)
    assert rows(pg, COPIES) == loaded
    files = {path: path.read_bytes() for path in (folders[0] / "audio").iterdir()}

    capsys.readouterr()
    correct()
    said = capsys.readouterr().out.splitlines()
    [(uid,)] = rows(pg, "SELECT uid FROM radio.recording WHERE id=1")
    assert said[0].startswith(f"recording {uid} calls 2 with audio 2 seconds ")
    assert said[1].startswith("dry run: recordings 1 calls 2 with audio 2 seconds ")
    assert everything(pg) == before
    # The baseline now requires the ledger. A dry run must still make no mark.
    assert rows(pg, "SELECT * FROM radio.encrypted_copy") == []

    correct("--apply")
    assert capsys.readouterr().out.splitlines()[1].startswith("marked recordings 1 calls 2 ")
    assert rows(pg, COPIES) == marked
    after = everything(pg)
    assert {name: len(found) for name, found in after.items() if name != "recording_activity"} == {
        name: len(found) for name, found in before.items() if name != "recording_activity"
    }
    counts = "SELECT encrypted,sum(events)::int FROM radio.recording_activity WHERE kind='call' GROUP BY 1 ORDER BY 1"
    assert rows(pg, counts) == [(False, 5), (True, 3)]
    groups = """SELECT count(DISTINCT e.encrypted) FROM radio.conversation_members m
        JOIN radio.event e ON e.id=m.call GROUP BY m.conversation"""
    assert set(rows(pg, groups)) == {(1,)}
    assert set(
        rows(
            pg,
            """SELECT t.state,t.text FROM radio.call_transcript t JOIN radio.event e ON e.id=t.event_id
            WHERE e.encrypted AND e.fields->>'made_up'<>'flagged'""",
        )
    ) == {("not allowed", None)}

    capsys.readouterr()
    correct("--apply")
    assert capsys.readouterr().out == "marked recordings 0 calls 0 with audio 0 seconds 0\n"
    assert everything(pg) == after

    reload(pg, act, folders[0])
    assert rows(pg, COPIES) == marked
    assert rows(pg, counts) == [(False, 5), (True, 3)]
    assert rows(pg, "SELECT DISTINCT status,mp3 IS NOT NULL FROM radio.encrypted_copy") == [
        ("audio", True)
    ]

    capsys.readouterr()
    correct("--undo")
    assert "dry run: recordings 1 calls 2" in capsys.readouterr().out
    assert rows(pg, COPIES) == marked
    correct("--undo", "--apply")
    assert rows(pg, COPIES) == loaded
    assert rows(pg, counts) == [(False, 7), (True, 1)]
    reload(pg, act, folders[0])
    assert rows(pg, COPIES) == loaded
    assert {path: path.read_bytes() for path in (folders[0] / "audio").iterdir()} == files


def test_undo_puts_everything_back(heard_twice):
    pg, _, _, correct = heard_twice
    before = everything(pg)
    correct("--apply")
    assert everything(pg) != before
    correct("--undo", "--apply")
    assert everything(pg) == before


def test_later_result_that_says_encrypted_itself(heard_twice):
    """An undo then gives back what that result said, and not the audio of the earlier one."""
    pg, act, folders, correct = heard_twice
    correct("--apply")
    with closing(sqlite3.connect(folders[0] / "harvest.db")) as db, db:
        db.execute(
            """UPDATE calls SET encrypted=1,status='encrypted-skip',mp3=NULL,
            fields=json_set(fields,'$.encrypted',json('true'),'$.status','encrypted-skip')
            WHERE json_extract(fields,'$.made_up') LIKE 'near%'"""
        )
        db.execute(
            """UPDATE call_observations SET encrypted=1,available=0,restricted=1
            WHERE call IN (SELECT id FROM calls WHERE json_extract(fields,'$.made_up') LIKE 'near%')"""
        )
    reload(pg, act, folders[0])
    now = rows(pg, COPIES)
    correct("--undo", "--apply")
    assert rows(pg, COPIES) == now
    assert [row[1] for row in now] == [True, True, True, False, False, False]
