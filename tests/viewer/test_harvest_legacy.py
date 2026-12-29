"""Read old harvest results after the samples are gone, without today's SQLite writer."""

import hashlib
import json
import sqlite3
from contextlib import closing
from dataclasses import replace
from datetime import datetime
from pathlib import Path

import numpy as np
import pytest

from airsweeper.harvest import cluster, leases
from airsweeper.sigmf import write_meta
from airsweeper.synth.scene import write_scene

pytest_plugins = ["tests.test_listen_search"]

# The common DDL is frozen from listen_store.sql, listen_observations.sql,
# listen_store.py and harvest/store.py at v0.4.0. The queue added the tables
# from listen_conversations.py. v0.5.0 and v0.6.0 also have three new indexes.
CONVERSATIONS = """
CREATE TABLE conversations(
  id TEXT PRIMARY KEY, version INTEGER NOT NULL, reason TEXT NOT NULL,
  uncertain INTEGER NOT NULL, start_utc TEXT, end_utc TEXT);
CREATE TABLE conversation_members(
  conversation TEXT REFERENCES conversations ON DELETE CASCADE,
  ordinal INTEGER NOT NULL, call BIGINT PRIMARY KEY REFERENCES calls(id) ON DELETE CASCADE,
  copy_of BIGINT REFERENCES calls(id) ON DELETE CASCADE, speaker TEXT, gap_seconds DOUBLE PRECISION,
  UNIQUE(conversation,ordinal));
CREATE TABLE conversation_limits(mode TEXT PRIMARY KEY, seconds DOUBLE PRECISION NOT NULL);
CREATE TABLE conversation_gaps(
  mode TEXT, reason TEXT, half_seconds INTEGER, total BIGINT, PRIMARY KEY(mode,reason,half_seconds));
"""
INDEXES = """
CREATE INDEX conversation_member_copy ON conversation_members(copy_of);
CREATE INDEX position_call ON positions(call);
CREATE INDEX message_link ON messages(recording, frequency_hz, utc);
"""


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def snapshot(folder):
    return {str(p.relative_to(folder)): digest(p) for p in folder.rglob("*") if p.is_file()}


def capture(root, number):
    folder = root / str(number)
    start = f"2026-01-01T00:00:0{number}Z"
    meta = write_scene(folder, "same", np.zeros(48000, np.complex64), 200000000, 48000, start=start)
    (folder / meta.file).unlink()
    # Only the sidecar naming the former compressed recording survives.
    write_meta(folder, replace(meta, file=meta.file + ".zst"))
    return {
        "metadata": str(folder / "same.sigmf-meta"),
        "channels": ["200000000:15000:observe"],
        "memory_mib": 32,
    }


def result(folder, layout, entries, change=None):
    folder.mkdir(parents=True, mode=0o700)
    path = folder / "harvest.db"
    path.touch(mode=0o600)
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript(Path(__file__).with_name("legacy_harvest.sql").read_text())
        db.execute(
            "INSERT INTO runs(id,program,version,settings,result) VALUES(1,'harvest','old','{}','ok')"
        )
        if layout == "loose":
            db.execute(
                "CREATE TABLE harvest_releases(run integer primary key references runs(id),pin text not null)"
            )
            db.execute("INSERT INTO harvest_releases VALUES(1,'old')")
        else:
            db.executescript(CONVERSATIONS)
            if layout == "indexed":
                db.executescript(INDEXES)
        for local, (number, entry) in enumerate(entries, 1):
            source = entry["metadata"]
            data = Path(source).with_suffix(".sigmf-data.zst")
            start = f"2026-01-01T00:00:0{number}Z"
            uid = f"{number:x}" * 64
            db.execute(
                "INSERT INTO recordings VALUES(?,?,'synthetic',200000000,48000,?,1)",
                (local, str(data), start),
            )
            db.execute("INSERT INTO recording_identity VALUES(?,?,?)", (uid, local, str(data)))
            stamp = [[start, "synthetic", 200000000, 48000], data.name, 1024, 1, 2]
            db.execute("INSERT INTO indexed_input VALUES(?,?)", (source, json.dumps(stamp)))
            version = f"old-{number}"
            db.execute(
                "INSERT INTO work VALUES(?,200000000,15000,'observe',1,?,'done',1,NULL)",
                (source, json.dumps({"build": version})),
            )
            db.execute(
                "INSERT INTO result VALUES(?,200000000,15000,'observe',0,'found',0,1,?,'measured','example',0,0)",
                (source, -30 - number),
            )
            fields = {"decoder": "observe", "decoder_version": version, "timing": "window"}
            db.execute(
                """INSERT INTO observations(event_key,run,recording,sample_offset,utc,frequency_hz,protocol,width_hz,duration_s,level_db,fields)
                VALUES(?,1,?,12000,?,200000000,'example',15000,0.5,-40,?)""",
                (f"{number + 4:x}" * 64, local, start[:-1] + ".250Z", json.dumps(fields)),
            )
        if change:
            db.execute(change)
    if layout == "loose":
        return path
    (folder / "checks").mkdir()
    (folder / "checks/read.json").write_text(json.dumps({"gate": layout}))
    manifest = folder / "manifest.json"
    manifest.write_text(
        json.dumps({"arithmetic": {"OMP_NUM_THREADS": "1"}, "files": snapshot(folder)})
    )
    return manifest


def queue(tmp_path, dsn, entries):
    plan = tmp_path / "plan"
    plan.write_text("".join(json.dumps(row) + "\n" for row in entries))
    cfg = {
        "node": "test",
        "plan": str(plan),
        "release": "old",
        "dsn_file": str(dsn),
        "spool": str(tmp_path / "spool"),
        "results": str(tmp_path / "results"),
        "workers": 1,
        "threads": 1,
        "budget_mib": 128,
        "copy_slots": 1,
        "floor_bytes": 0,
        "result_floor_bytes": 0,
        "lease_seconds": 60,
    }
    settings = tmp_path / "settings"
    settings.write_text(json.dumps(cfg))
    key, _ = leases.read_plan(plan, "old")
    return cfg, key, str(settings)


def accept(pg, cfg, key, entries, layouts, change=None):
    leases.control(pg, key, "", "resume")
    for layout in layouts:
        lease = leases.claim(pg, key, cfg, [])
        assert lease is not None
        i = lease.ordinal
        folder = Path(cfg["results"]) / key / str(i) / str(lease.attempt)
        manifest = result(folder, layout, [(i, entries[i - 1])], change)
        assert leases.finish(pg, key, "test", i, lease.attempt, digest=digest(manifest))


def result_matrix(root):
    """Use the same sealed files for a release comparison and a repeat load."""
    from airsweeper.harvest import recording
    from tests.test_harvest_cluster import example

    for i, layout in enumerate(("loose", "first", "indexed"), 1):
        entry = capture(root, i)
        result(
            root / layout,
            layout,
            [(i, entry)],
            f"""INSERT INTO calls(event_key,run,recording,utc,frequency_hz,protocol,status,seconds,encrypted,fields)
            VALUES('{str(i) * 64}',1,1,'2026-01-01T00:00:0{i}Z',200000000,'dmr','encrypted-skip',0.5,1,
                '{{"decoder":"observe","decoder_version":"old-{i}","network":"example","source":"EX-A"}}')""",
        )
    entry = example(root, 4)
    entry["channels"] = ["200000000:15000:observe"]
    folder = root / "current"
    recording.record({"release": "example"}, entry, folder, folder)


def replay_matrix(pg, root):
    """Read each layout, comparing every persisted row including import clocks on replay."""
    from psycopg import sql

    from airsweeper import listen_search
    from airsweeper.harvest import replica

    pg.execute(leases.SCHEMA, prepare=False)
    replica.initialise(pg)
    for layout in ("loose", "first", "indexed", "current"):
        folder = root / layout
        path = folder / "harvest.db"
        replica._check_layout(path)
        seal = digest(path if layout == "loose" else folder / "manifest.json")
        listen_search.sync(
            pg,
            path,
            recording=1 if layout == "loose" else None,
            owner=layout,
            # This matrix replays the old files selected by the offline importer.
            historical=layout != "current",
            part="events",
            digest=seal,
            sidecars={} if layout == "loose" else replica.sidecars([(folder, seal)]),
        )
    # Snapshot every physical table and the logical event rows across partitions.
    tables = pg.execute("""SELECT tablename FROM pg_tables WHERE schemaname='radio'
        UNION SELECT viewname FROM pg_views WHERE schemaname='radio' AND viewname='event'""").fetchall()
    return {
        table: [
            row
            for (row,) in pg.execute(
                sql.SQL("SELECT to_jsonb(t.*) FROM radio.{} t ORDER BY to_jsonb(t.*)").format(
                    sql.Identifier(table)
                )
            )
        ]
        for (table,) in tables
    }


def test_repeat_result_matrix(postgres, tmp_path):
    pg, _ = postgres
    result_matrix(tmp_path)
    before = snapshot(tmp_path)
    once = replay_matrix(pg, tmp_path)
    assert {r["source"] for r in once["harvest_source"]} == {"loose", "first", "indexed", "current"}
    assert len(once["recording"]) == 4
    assert {row["status"] for row in once["call"]} == {"encrypted-skip"}
    assert {row["network"] for row in once["party"]} == {"example"}
    assert {row["event_key"] for row in once["event"]} >= {str(i) * 64 for i in (5, 6, 7)}
    assert replay_matrix(pg, tmp_path) == once
    assert snapshot(tmp_path) == before


def test_load_old_results(postgres, tmp_path):
    pg, dsn = postgres
    entries = [capture(tmp_path, i) for i in range(1, 5)]
    cfg, key, settings = queue(tmp_path, dsn, entries)
    root = Path(cfg["results"])
    # Reverse the two local ids relative to the plan. Every basename is identical.
    loose = result(root / "loose", "loose", [(4, entries[3]), (3, entries[2])])
    prior = snapshot(root)
    cluster.command([settings, "seed", "--legacy", str(loose)])
    assert snapshot(root) == prior
    accept(pg, cfg, key, entries, ["first", "indexed"])
    before = snapshot(root)
    cluster.command([settings, "load", "--legacy", str(loose)])
    assert snapshot(root) == before
    assert pg.execute(
        "SELECT ordinal,legacy_id,loaded IS NOT NULL,load_error FROM radio.harvest_job ORDER BY ordinal"
    ).fetchall() == [
        (1, None, True, None),
        (2, None, True, None),
        (3, 2, True, None),
        (4, 1, True, None),
    ]
    rows = pg.execute("""SELECT r.uid,r.path,r.start,e.t,e.freq_hz,d.name,d.version,m.peak_db,
        r.setup->'arithmetic',r.setup->'checks' FROM radio.recording r
        JOIN radio.event e ON e.recording_id=r.id
        JOIN radio.decoder d ON d.id=e.decoder_id
        JOIN radio.reading_minute m ON m.recording_id=r.id AND m.decoder_id=d.id
        ORDER BY r.uid""").fetchall()
    assert len(rows) == 4
    for i, row in enumerate(rows, 1):
        assert row[0].hex == str(i) * 32
        assert row[1:8] == (
            str(tmp_path / str(i) / "same.sigmf-data.zst"),
            datetime.fromisoformat(f"2026-01-01T00:00:0{i}Z"),
            datetime.fromisoformat(f"2026-01-01T00:00:0{i}.250Z"),
            200000000,
            "observe",
            f"old-{i}",
            -30 - i,
        )
    assert [r[8:] for r in rows] == [
        ({"OMP_NUM_THREADS": "1"}, [{"gate": "first"}]),
        ({"OMP_NUM_THREADS": "1"}, [{"gate": "indexed"}]),
        (None, None),
        (None, None),
    ]


@pytest.mark.parametrize(
    "change",
    [
        "PRAGMA user_version=99",
        "UPDATE harvest_format SET version=99",
        "ALTER TABLE work RENAME TO other_work",
    ],
)
def test_unknown_result_layout(postgres, tmp_path, capsys, change):
    pg, dsn = postgres
    entries = [capture(tmp_path, 1)]
    cfg, key, settings = queue(tmp_path, dsn, entries)
    cluster.command([settings, "seed"])
    accept(pg, cfg, key, entries, ["indexed"], change)
    root = Path(cfg["results"])
    before = snapshot(root)
    cluster.command([settings, "load"])
    assert snapshot(root) == before
    loaded, error = pg.execute("SELECT loaded,load_error FROM radio.harvest_job").fetchone()
    assert loaded is None and error
    assert pg.execute("SELECT path FROM radio.recording").fetchall() == []
    output = capsys.readouterr()
    assert "harvest.db" in output.out + output.err + error
    assert "1/1/harvest.db" in output.err
    assert str(tmp_path) not in output.err


def test_unknown_legacy_layout(postgres, tmp_path, capsys):
    pg, dsn = postgres
    entries = [capture(tmp_path, i) for i in (1, 2)]
    cfg, _, settings = queue(tmp_path, dsn, entries)
    root = Path(cfg["results"])
    old = result(root / "loose", "loose", enumerate(entries, 1), "DROP TABLE harvest_format")
    loose = old.rename(old.with_name("prior.db"))
    before = snapshot(root)
    cluster.command([settings, "seed", "--legacy", str(loose)])
    cluster.command([settings, "load", "--legacy", str(loose)])
    assert snapshot(root) == before
    assert pg.execute("SELECT loaded,load_error FROM radio.harvest_job").fetchall() == [
        (None, "ValueError"),
        (None, "ValueError"),
    ]
    assert pg.execute("SELECT path FROM radio.recording").fetchall() == []
    errors = capsys.readouterr().err
    assert "prior.db" in errors and str(tmp_path) not in errors
