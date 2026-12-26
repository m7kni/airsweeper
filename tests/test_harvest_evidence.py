"""Load everything a sealed recording holds, and top up recordings an older release loaded."""

import hashlib
import json
import shutil
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from airsweeper.harvest import bundles, cluster, leases, recording, replica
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
