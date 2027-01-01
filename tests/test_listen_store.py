"""Private store through listen using generated samples and invented report rows."""

import csv
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from importlib.resources import files

import numpy as np
import pytest

from airsweeper import cli, listen_conversations, listen_store
from airsweeper.synth import generators
from airsweeper.synth.scene import Placement, mix, write_scene


def test_immutable_store_refuses_nonempty_wal(tmp_path):
    path = tmp_path / "listen.db"
    wal = tmp_path / "listen.db-wal"
    query = "SELECT id FROM runs ORDER BY id"
    with listen_store.run(path, {}) as (_, first):
        pass
    with listen_store.run(path, {}) as (writer, second):
        assert wal.stat().st_size > 0
        with closing(listen_store._open(path, read_only=True)) as reader:
            assert [row[0] for row in reader.execute(query)] == [first, second]
        with (
            pytest.raises(ValueError, match="WAL"),
            closing(listen_store._open(path, read_only=True, immutable=True)) as db,
        ):
            pytest.fail(f"immutable read returned run ids {[row[0] for row in db.execute(query)]}")
        assert (
            writer.execute("SELECT result FROM runs WHERE id=?", (second,)).fetchone()[0]
            == "running"
        )

    with closing(listen_store._open(path, read_only=True, immutable=True)) as db:
        assert [row[0] for row in db.execute(query)] == [first, second]
    wal.touch(mode=0o600)
    with closing(listen_store._open(path, read_only=True, immutable=True)) as db:
        assert [row[0] for row in db.execute(query)] == [first, second]
    wal.chmod(0o644)
    with pytest.raises(ValueError, match="private database"):
        listen_store._open(path, read_only=True, immutable=True)


def test_database_opt_in(tmp_path):
    hz = 440_000_000
    iq = mix([Placement(generators()["aprs"], hz, 30)], hz, 50000, 12, np.random.default_rng(1))
    write_scene(tmp_path / "recordings", "a", iq, hz, 50000)
    dest = tmp_path / "result"
    path = dest / "listen.db"
    args = [
        "listen",
        "440",
        "--mode",
        "aprs",
        "--data",
        str(tmp_path),
        "--out",
        str(dest),
        "--database",
        str(path),
    ]
    assert cli.main(args) == 0
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT count(*) FROM messages").fetchone() == (0,)
        assert db.execute("SELECT count(*) FROM positions").fetchone() == (0,)
    for _ in range(2):
        assert cli.main([*args, "--save-data"]) == 0
    assert path.stat().st_mode & 0o077 == 0
    assert not list(dest.glob("*.jsonl"))
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("PRAGMA journal_mode").fetchone() == ("wal",)
        assert db.execute("PRAGMA user_version").fetchone() == (2,)
        n = db.execute("SELECT count(*) FROM positions").fetchone()[0]
        assert n and db.execute(
            "SELECT count(*) FROM messages JOIN positions ON message=messages.id WHERE passed=1"
        ).fetchone() == (n,)
        assert (
            db.execute(
                "SELECT count(*) FROM messages WHERE passed=1 AND json_extract(fields, '$.decoded.report.kind')='message'"
            ).fetchone()[0]
            > 0
        )
    out = tmp_path / "fixes"
    assert (
        cli.main(
            [
                "listen",
                "query",
                "--database",
                str(path),
                "--format",
                "geojson",
                "--output",
                str(out),
            ]
        )
        == 0
    )
    features = json.loads(out.read_text())["features"]
    assert len(features) == n and all(f["geometry"]["coordinates"] == [0, 0] for f in features)


def test_import_and_query(tmp_path):
    path = tmp_path / "listen.db"
    row = {
        "recording": "generated",
        "mode": "sample",
        "frequency_hz": 440000000,
        "utc": "2025-01-01T00:00:00Z",
        "decoded": {"text": "synthetic", "frame_hex": "ab"},
        "passed": True,
        "check": "test",
    }
    (tmp_path / "messages.jsonl").write_text(json.dumps(row) + "\n")
    (tmp_path / "calls.csv").write_text(
        "recording,mode,mhz,utc,file,status\ngenerated,test,440,2025-01-01T00:00:01Z,a.mp3,audio\n"
    )
    args = ["listen", "import", "--database", str(path), str(tmp_path)]
    assert cli.main(args) == 0
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT count(*) FROM messages").fetchone() == (0,)
    with ThreadPoolExecutor(3) as pool:
        assert (
            list(pool.map(lambda _: listen_store.command([*args[1:], "--save-data"]), range(6)))
            == [0] * 6
        )
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT raw FROM messages").fetchall() == [(b"\xab",)]
        assert db.execute("SELECT count(*) FROM calls").fetchone() == (1,)
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
    out = tmp_path / "report"
    args = [
        "listen",
        "query",
        "--database",
        str(path),
        "--mhz",
        "440",
        "--protocol",
        "sample",
        "--text",
        "the",
        "--from",
        row["utc"],
        "--format",
        "csv",
        "--output",
        str(out),
    ]
    assert cli.main(args) == 0
    with out.open() as f:
        assert [r["text"] for r in csv.DictReader(f)] == ["synthetic"]
    assert cli.main(args) == 1


def test_query_calls_overlays_publication_without_mutating_fields(tmp_path):
    path = tmp_path / "listen.db"
    clear = {
        "mode": "dmr",
        "frequency_hz": 440000000,
        "seconds": 2,
        "source": "left",
        "recording": "take0",
        "receiver": "receiver0",
        "utc": "2026-01-01T00:00:00.000Z",
        "slot": 1,
        "event_index": 0,
        "encrypted": False,
        "status": "audio",
        "file": "placeholder.mp3",
    }
    encrypted = {
        **clear,
        "recording": "take1",
        "receiver": "receiver1",
        "utc": "2026-01-01T00:00:00.010Z",
        "encrypted": True,
        "status": "encrypted-skip",
        "file": "",
    }
    alone = {
        **clear,
        "frequency_hz": 440020000,
        "recording": "take2",
        "receiver": "receiver2",
        "file": "alone.mp3",
    }
    with listen_store.run(path, {}) as (db, run):
        listen_store.write(db, run, tmp_path, [("calls", row) for row in (clear, encrypted, alone)])
        listen_conversations.rebuild(db)
    out = tmp_path / "calls.jsonl"
    assert (
        cli.main(
            ["listen", "query", "--kind", "calls", "--database", str(path), "--output", str(out)]
        )
        == 0
    )
    rows = {row["receiver"]: row for row in map(json.loads, out.read_text().splitlines())}
    assert rows["receiver0"]["encrypted"] is True
    assert rows["receiver0"]["status"] == "encrypted-skip"
    assert "file" not in rows["receiver0"] and "mp3" not in rows["receiver0"]
    assert rows["receiver2"]["encrypted"] is False
    assert rows["receiver2"]["status"] == "audio"
    assert rows["receiver2"]["file"] == "alone.mp3"
    with closing(sqlite3.connect(path)) as db:
        (stored,) = db.execute(
            """SELECT c.fields FROM calls c JOIN recordings r ON r.id=c.recording
            WHERE r.radio='receiver0'"""
        ).fetchone()
    assert json.loads(stored) == {
        **clear,
        "parties": [{"scheme": "dmr-radio", "role": "sender", "value": "left"}],
    }


def test_existing_store_upgrades_replacement_trigger(tmp_path):
    path = tmp_path / "listen.db"
    centre = 440_000_000
    start = "2026-01-01T00:00:00Z"

    def recording(name):
        return {
            "path": str(tmp_path / f"{name}.sigmf-data"),
            "radio": name,
            "start": start,
            "hz": centre,
            "fs": 48_000,
            "samples": 96_000,
        }

    def call(encrypted):
        return "calls", {
            "mode": "dmr",
            "frequency_hz": centre,
            "sample_offset": 0,
            "utc": start,
            "seconds": 2,
            "slot": 1,
            "source": "one",
            "destination": "group",
            "event_index": 0,
            "encrypted": encrypted,
            "status": "encrypted-skip" if encrypted else "audio",
            "file": "" if encrypted else "clear.mp3",
        }

    with listen_store.run(path, {}) as (db, run):
        listen_store.replace(
            db,
            run,
            tmp_path,
            [call(False)],
            recording("clear"),
            frequency_hz=centre,
            decoder="listen-dmr",
            generation=1,
        )
        listen_store.replace(
            db,
            run,
            tmp_path,
            [call(True)],
            recording("noisy"),
            frequency_hz=centre,
            decoder="listen-dmr",
            generation=1,
        )
    old = """CREATE TRIGGER replace_call AFTER UPDATE OF run ON calls BEGIN
        UPDATE calls SET encrypted=1,mp3=NULL,status='encrypted-skip',
            fields=json_set(json_remove(fields,'$.file','$.mp3'),'$.encrypted',json('true'),
                            '$.status','encrypted-skip') WHERE id=new.id AND old.encrypted AND new.mp3 IS NOT NULL
            AND EXISTS(SELECT 1 FROM call_observations WHERE call=new.id AND NOT encrypted);
        UPDATE call_observations SET encrypted=new.encrypted,
            available=new.mp3 IS NOT NULL AND NOT new.encrypted,restricted=new.encrypted
            WHERE call=new.id;
        END"""
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("DROP TRIGGER replace_call")
        db.execute(old)
    expected_audio = str(tmp_path / "clear.mp3")
    with listen_store.run(path, {}) as (db, run):
        (sql,) = db.execute(
            "SELECT sql FROM sqlite_schema WHERE type='trigger' AND name='replace_call'"
        ).fetchone()
        assert sql == listen_store.REPLACE_CALL
        listen_store.replace(
            db,
            run,
            tmp_path,
            [call(False)],
            recording("clear"),
            frequency_hz=centre,
            decoder="listen-dmr",
            generation=2,
        )
        db.execute(
            "DELETE FROM calls WHERE recording=(SELECT id FROM recordings WHERE radio='noisy')"
        )
    with closing(sqlite3.connect(path)) as db:
        encrypted, status, mp3, fields = db.execute(
            """SELECT c.encrypted,c.status,c.mp3,c.fields FROM calls c
            JOIN recordings r ON r.id=c.recording WHERE r.radio='clear'"""
        ).fetchone()
        assert (encrypted, status, mp3) == (0, "audio", expected_audio)
        stored = json.loads(fields)
        assert stored["file"] == "clear.mp3"
        assert stored["encrypted"] is False and stored["status"] == "audio"


@pytest.mark.parametrize(
    ("mode", "source", "destination", "expected"),
    [
        ("dmr", "0", "0", []),
        ("nxdn48", 0, 7, [{"scheme": "nxdn48-group", "role": "group", "value": "7"}]),
        ("nxdn96", "5", "0", [{"scheme": "nxdn96-radio", "role": "sender", "value": "5"}]),
    ],
)
def test_import_call_with_unknown_address(tmp_path, mode, source, destination, expected):
    path = tmp_path / "listen.db"
    row = {
        "recording": "generated",
        "mode": mode,
        "frequency_hz": 440000000,
        "utc": "2025-01-01T00:00:00Z",
        "source": source,
        "destination": destination,
    }
    (tmp_path / "calls.jsonl").write_text(json.dumps(row) + "\n")
    assert cli.main(["listen", "import", "--database", str(path), str(tmp_path)]) == 0
    with closing(sqlite3.connect(path)) as db:
        (fields,) = db.execute("SELECT fields FROM calls").fetchone()
    data = json.loads(fields)
    assert (data["source"], data["destination"]) == (source, destination)
    assert data.get("parties", []) == expected


def test_reject_unchecked_and_public(tmp_path):
    path = tmp_path / "private" / "listen.db"
    row = {
        "utc": "2025-01-01T00:00:00Z",
        "mode": "test",
        "latitude": 0,
        "longitude": 0,
        "frequency_hz": 10,
        "passed": False,
    }
    with listen_store.run(path, {}) as (db, ident):
        with pytest.raises(ValueError, match="clear data"):
            listen_store.write(db, ident, tmp_path, [("positions", row)])
        assert db.execute("SELECT count(*) FROM messages").fetchone()[0] == 0
    path.chmod(0o644)
    assert cli.main(["listen", "query", "--database", str(path)]) == 1


def test_checked_fields():
    from airsweeper import listen_fields as read
    from airsweeper.synth import fourfsk, trunking

    rng = np.random.default_rng(3)
    x = trunking.make_mpt1327(rng, 1)
    messages = list(read.mpt(x, 48000))
    assert len(messages) >= 7
    assert all(row["type"] == "aloha" for _, row in messages)
    assert not list(read.mpt(rng.permutation(x), 48000))
    assert not list(read.mpt(x * np.exp(2j * np.pi * np.arange(len(x)) / 4), 48000))
    assert read.mpt_word(trunking.mpt_address(rng) ^ 1, False) is None
    info = fourfsk.csbk(49, np.zeros(64, np.uint8))
    encoded = fourfsk.bptc(info).reshape(-1, 2)
    dibits = 2 * encoded[:, 0] + encoded[:, 1]
    row = read.dmr(dibits, 3)
    assert row and row["opcode"] == 49 and row["slot"] == 1
    info[17] ^= 1
    bad = fourfsk.bptc(info).reshape(-1, 2)
    assert read.dmr(2 * bad[:, 0] + bad[:, 1], 3) is None
    assert read.page("POCSAG512: Address:  1 Function: 2 Alpha: test")["text"] == "test"
    assert read.page("FLEX|1600/2|0|1|NUM|example")["type"] == "NUM"


def test_adjacent_carrier():
    from airsweeper.listen_fields import am_channel

    t = np.arange(50000) / 50000
    envelope = 1 + 0.3 * np.sin(2 * np.pi * 1200 * t)
    x = am_channel(envelope, 50000)
    y = am_channel(envelope * np.exp(2j * np.pi * 23800 * t), 50000)
    assert np.std(abs(x[200:-200])) > 0.2
    assert np.std(abs(y[200:-200])) < 0.001


@pytest.mark.parametrize("mode", ["mpt", "telemetry-4fsk"])
def test_narrow_packets(mode, tmp_path):
    from airsweeper.synth import telemetry, trunking

    hz = 440_000_000
    rng = np.random.default_rng(9)
    iq = (trunking.make_mpt1327 if mode == "mpt" else telemetry.four_level)(rng, 3)
    write_scene(tmp_path / "recordings", "demo", iq, hz, 48000)
    path = tmp_path / "results" / "listen.db"
    args = [
        "listen",
        "440",
        "--mode",
        mode,
        "--data",
        str(tmp_path),
        "--out",
        str(path.parent),
        "--database",
        str(path),
    ]
    assert cli.main(args) == 1
    for _ in range(2):
        assert cli.main([*args, "--save-data"]) == 0
        with closing(sqlite3.connect(path)) as db:
            assert (
                db.execute(
                    "SELECT count(*) FROM messages WHERE protocol=? AND passed=1 AND length(raw)>0",
                    (mode,),
                ).fetchone()[0]
                > 10
            )
            assert (
                db.execute("SELECT count(*) FROM messages").fetchone()
                == db.execute("SELECT count(DISTINCT utc) FROM messages").fetchone()
            )


def test_concurrent_fresh_connections(tmp_path):
    import subprocess
    import sys

    script = """import sys,time
from pathlib import Path
from airsweeper import listen_store
folder=Path(sys.argv[1])
for i in range(3):
    (folder/f"{i}-{sys.argv[2]}.ready").touch()
    end=time.monotonic()+20
    while len(list(folder.glob(f"{i}-*.ready")))<8:
        assert time.monotonic()<end
        time.sleep(.002)
    with listen_store.run(folder/f"{i}.db",{}):
        pass
"""
    jobs = [
        subprocess.Popen([sys.executable, "-c", script, str(tmp_path), str(i)]) for i in range(8)
    ]
    try:
        assert [p.wait(timeout=40) for p in jobs] == [0] * 8
    finally:
        for p in jobs:
            if p.poll() is None:
                p.kill()
                p.wait()
    for i in range(3):
        with closing(sqlite3.connect(tmp_path / f"{i}.db")) as db:
            assert db.execute("select count(*) from runs where result='ok'").fetchone() == (8,)


def test_kill_between_content_and_checkpoint(tmp_path):
    import subprocess
    import sys

    script = """import os,signal,sys
from pathlib import Path
from airsweeper import listen_store as store

path=Path(sys.argv[1])
row=dict(mode='test',frequency_hz=100,utc="2025-01-01T00:00:00Z",status="audio",file="a.mp3")
with store.run(path,{}) as state:
    if sys.argv[2]=='kill':
        def interrupt(sql):
            if "INTO progress" in sql:
                os.kill(os.getpid(),signal.SIGKILL)
        state[0].set_trace_callback(interrupt)
    store.save_batch(state,path.parent,dict(path="generated"),"retry",dict(messages=[],positions=[],calls=[row]))
"""
    path = tmp_path / "test.db"
    (tmp_path / "a.mp3").write_bytes(b"encoded")
    for step, n in (("kill", 0), ("retry", 1), ("again", 1)):
        result = subprocess.run(
            [sys.executable, "-c", script, str(path), step], check=False, timeout=15
        )
        assert result.returncode == (-9 if step == "kill" else 0)
        with closing(sqlite3.connect(path)) as db:
            for table in ("calls", "progress"):
                assert db.execute(f"select count(*) from {table}").fetchone() == (n,)
            assert db.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        assert len(list(tmp_path.glob("*.mp3"))) == 1


@pytest.mark.parametrize(
    ("change", "compatible"),
    [
        ({}, True),
        ({"receiver": None}, True),
        ({"centre_hz": 441_000_000}, False),
        ({"sample_rate": 96000}, False),
        ({"receiver": "second"}, False),
        ({"recording_start": "2025-01-01T00:00:00.000001Z"}, False),
        ({"recording_seconds": 3}, False),
        ({"recording_seconds": None, "recording_samples": 144000}, False),
    ],
)
def test_import_v1_recording_identity(tmp_path, change, compatible):
    path = tmp_path / "listen.db"
    path.touch(mode=0o600)
    source = str(tmp_path / "generated")
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript(files("airsweeper").joinpath("listen_store.sql").read_text())
        db.execute(
            """INSERT INTO recordings(id,path,radio,centre_hz,rate,start,seconds)
               VALUES(1,?,'first',440000000,48000,'2025-01-01T00:00:00Z',2)""",
            (source,),
        )
        # A real path can also occupy the usual disambiguating suffix.
        db.execute("INSERT INTO recordings(id,path) VALUES(2,?)", (source + "#new",))
    row = {
        "recording": "generated",
        "recording_uid": "new",
        "receiver": "first",
        "centre_hz": 440_000_000,
        "sample_rate": 48000,
        "recording_start": "2025-01-01T00:00:00.000000Z",
        "recording_seconds": 2,
        "utc": "2025-01-01T00:00:01Z",
        "frequency_hz": 440_000_000,
        "mode": "sample",
        "status": "audio",
        **change,
    }
    (tmp_path / "calls.jsonl").write_text(json.dumps(row) + "\n")
    for _ in range(2):
        assert cli.main(["listen", "import", "--database", str(path), str(tmp_path)]) == 0
    with closing(sqlite3.connect(path)) as db:
        assert db.execute(
            """SELECT i.uid,i.location,c.recording FROM calls c
               JOIN recording_identity i ON i.recording=c.recording"""
        ).fetchall() == [("new", source, 1 if compatible else 3)]
        assert db.execute("SELECT path,centre_hz FROM recordings WHERE id=1").fetchone() == (
            source,
            440_000_000,
        )


def test_moved_and_same_named_recordings(tmp_path):
    path = tmp_path / "database"
    data = {
        "recording": "identical-name",
        "utc": "2025-01-01T00:00:00Z",
        "frequency_hz": 10000,
        "mode": "sample",
        "file": "record.mp3",
        "slot": 1,
        "status": "audio",
    }
    folders = [tmp_path / name for name in ("a", "b", "moved")]
    for folder, checksum in zip(folders, ("a", "b", "a"), strict=True):
        folder.mkdir()
        (folder / "calls.jsonl").write_text(
            json.dumps(dict(data, recording_checksum=checksum)) + "\n"
        )
    assert cli.main(["listen", "import", "--database", str(path), *map(str, folders)]) == 0
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("select count(*) from recordings").fetchone() == (2,)
        assert db.execute("select count(*) from calls").fetchone() == (2,)
        assert {v[0] for v in db.execute("select mp3 from calls")} == {
            str(f / "record.mp3") for f in folders[1:]
        }
    # A legacy report without any capture metadata can only be scoped to its export.
    for folder in folders[:2]:
        (folder / "calls.jsonl").write_text(json.dumps(data) + "\n")
    assert (
        cli.main(
            ["listen", "import", "--database", str(tmp_path / "legacy"), *map(str, folders[:2])]
        )
        == 0
    )
    with closing(sqlite3.connect(tmp_path / "legacy")) as db:
        assert db.execute("select count(*) from calls").fetchone() == (2,)


def test_missing_final_write_is_an_error(tmp_path):
    with (
        pytest.raises(sqlite3.IntegrityError, match="missing run"),
        listen_store.run(tmp_path / "results", {}) as (db, run),
    ):
        db.execute("DELETE FROM runs WHERE id=?", (run,))


def test_replace_range_and_observations(tmp_path):
    recording = {
        "path": "example.zst",
        "fs": 48000,
        "hz": 30000000,
        "start": "2025-01-01T00:00:00Z",
    }
    path = tmp_path / "results.db"
    with listen_store.run(path, {}, program="harvest") as (db, run):
        row = {
            "frequency_hz": 30000000,
            "mode": "example",
            "sample_offset": 10,
            "utc": recording["start"],
        }
        obs = dict(
            row,
            width_hz=1500,
            duration_s=0.01,
            level_db=-48,
            symbol_rate=2400,
            modulation="FSK",
            group_id="example",
            layout="unsigned bytes",
            sync="four octets",
            deviation_hz=1200,
        )
        for _ in range(2):
            with db:
                listen_store.insert(db, run, tmp_path, [("observations", obs)], recording)

        def replay(gen, offsets, first=0, stop=200):
            with db:
                return listen_store.replace(
                    db,
                    run,
                    tmp_path,
                    [
                        (
                            "messages",
                            dict(
                                row,
                                passed=True,
                                check="synthetic",
                                sample_offset=at,
                                decoded={
                                    "text": "some test words",
                                    "frame_hex": "55",
                                    "layout": "one byte",
                                },
                            ),
                        )
                        for at in offsets
                    ],
                    recording,
                    frequency_hz=30000000,
                    decoder="example",
                    generation=gen,
                    first=first,
                    stop=stop,
                )

        def counts(n):
            assert db.execute("select count(*) from messages").fetchone()[0] == n
            assert (
                db.execute("select count(*) from search where search MATCH 'words'").fetchone()[0]
                == n
            )
            assert (
                db.execute("select count(*) from observations where sample_offset=10").fetchone()[0]
                == 1
            )

        replay(1, [10, 110])
        counts(2)
        replay(2, [10, 20, 110])
        counts(3)
        replay(3, [30], stop=110)
        counts(2)
        assert {r[0] for r in db.execute("select sample_offset from messages")} == {30, 110}
        with pytest.raises(ValueError, match="older"):
            replay(2, [20])
        with pytest.raises(ValueError, match="outside"):
            replay(4, [120], stop=100)
        counts(2)
        with pytest.raises(RuntimeError), db:
            replay_rows = [
                (
                    "messages",
                    dict(row, passed=True, check="synthetic", decoded={"text": "new words"}),
                )
            ]
            listen_store.replace(
                db,
                run,
                tmp_path,
                replay_rows,
                recording,
                frequency_hz=30000000,
                decoder="example",
                generation=4,
            )
            raise RuntimeError("queue interrupted")
        counts(2)
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


def test_upgrade_and_enrich(tmp_path):
    from pathlib import Path

    path = tmp_path / "store.db"
    with closing(sqlite3.connect(path)) as db:
        db.executescript(Path(listen_store.__file__).with_suffix(".sql").read_text())
        db.execute("INSERT INTO recordings(path) VALUES('old')")
        db.commit()
    row = {
        "sample_offset": 4,
        "mode": "sample",
        "frequency_hz": 100000000,
        "utc": "2025-01-01T00:00:00Z",
        "passed": True,
        "check": "example",
        "decoded": {"frame_hex": "12", "text": "before", "part": 1},
    }
    path.chmod(0o600)
    with listen_store.run(path, {}) as (db, run):
        with db:
            for fields in (row["decoded"], {"frame_hex": "12", "text": "after"}):
                listen_store.insert(
                    db, run, tmp_path, [("messages", {**row, "decoded": fields})], {"path": "old"}
                )
        assert db.execute("SELECT count(*) FROM recordings").fetchone()[0] == 1
        assert db.execute("SELECT count(*) FROM messages").fetchone()[0] == 1
        assert (
            db.execute("SELECT count(*) FROM search WHERE search MATCH 'after'").fetchone()[0] == 1
        )
        assert (
            db.execute("SELECT count(*) FROM search WHERE search MATCH 'before'").fetchone()[0] == 0
        )
        assert (
            db.execute("SELECT json_extract(fields,'$.decoded.part') FROM messages").fetchone()[0]
            == 1
        )


def test_matching_capture_metadata_does_not_identify_a_recording(tmp_path):
    first = {
        "start": "2025-01-01T00:00:00Z",
        "hz": 10000,
        "fs": 50000,
        "samples": 50000,
        "radio": "test",
        "path": str(tmp_path / "a"),
    }
    second = dict(first, path=str(tmp_path / "b"))
    assert listen_store.identity(first) != listen_store.identity(second)
    assert listen_store.identity(dict(first, sha256="a")) == listen_store.identity(
        dict(second, sha256="a")
    )


def test_reader_metadata(tmp_path):
    row = {"mode": "dmr", "frequency_hz": 10000, "sample_offset": 22, "utc": "2025-01-01T00:00:00Z"}
    device = {"scheme": "sensor", "value": "0001"}
    measure = {"name": "temperature", "unit": "K", "value": 250.5, "party": device}
    decoded = {
        "parties": [dict(device, role="device")],
        "measurements": [measure],
        "snr_db": 8,
        "decoder": "reader",
        "decoder_version": "v2",
    }
    with listen_store.run(tmp_path / "test.db", {}) as (db, r):
        listen_store.write(
            db,
            r,
            tmp_path,
            [
                ("messages", dict(row, decoded=decoded)),
                ("calls", dict(row, dbfs=-10, source=7, destination=2)),
            ],
            {"path": "test"},
        )
        msg = db.execute("select * from messages").fetchone()
        assert (msg["decoder"], msg["version"], msg["snr"]) == ("reader", "v2", 8)
        assert json.loads(msg["fields"])["measurements"] == [measure]
        data = json.loads(db.execute("select fields from calls").fetchone()[0])
        assert data["level_db"] == -10
        assert data["parties"] == [
            {"scheme": "dmr-radio", "role": "sender", "value": "7"},
            {"scheme": "dmr-group", "role": "group", "value": "2"},
        ]
        for invalid in (
            [measure, measure],
            [dict(measure, value="oops")],
            [dict(measure, party=dict(device, value="other"))],
        ):
            with pytest.raises(ValueError):
                listen_store.write(
                    db,
                    r,
                    tmp_path,
                    [("messages", dict(row, decoded=dict(decoded, measurements=invalid)))],
                    {"path": "test"},
                )


def test_replay_matches_clean_export(tmp_path, monkeypatch):
    """An independent model of the rows, including coincident calls on one slot."""
    import random
    from datetime import UTC, datetime, timedelta

    from airsweeper import listen
    from airsweeper.listen.sync import Transmission

    rng = random.Random(346)
    hz = 440_000_000
    start = datetime(2025, 1, 1, tzinfo=UTC)
    path = tmp_path / "channel"
    np.ones(4800, np.complex64).tofile(path)
    monkeypatch.setattr(listen, "transmissions", lambda *_: [Transmission(0, 4800, 0, "dmr", True)])
    expected_calls = set()
    expected_messages = set()
    clean, replay = [], []
    for k in range(5):
        source = tmp_path / str(k) / "same.iq"
        source.parent.mkdir()
        source.touch()
        cut = listen.Cut(
            source,
            start,
            48000,
            hz,
            48000,
            "cf32_le",
            1.0,
            0,
            4800,
            (),
            "test",
            source_samples=9600,
        )
        pairs = [(str(i), str(rng.randrange(10))) for i in range(rng.randint(2, 6))]
        encrypted = [listen.Call(None, 0, 0.1, 1, dst, src, encrypted=True) for src, dst in pairs]

        def decode(*_, items=encrypted):
            return items, []

        monkeypatch.setattr(listen, "decode", decode)
        for src, dst in pairs:
            expected_calls.add((str(source), "encrypted-skip", src, dst, 0.1))
        expected_calls.add((str(source), "audio", "7", "3", 1.0))
        expected_calls.add((str(source), "audio", "8", "4", 1.0))
        messages = []
        for j in range(rng.randint(1, 5)):
            messages.append(
                {
                    "utc": (start + timedelta(milliseconds=j)).isoformat(),
                    "mode": "test",
                    "frequency_hz": hz,
                    "sample_offset": j * 48,
                    "passed": True,
                    "check": "test",
                    "decoded": {"text": str(j)},
                }
            )
            expected_messages.add((str(source), str(j)))
        for attempt in range(5):
            rng.shuffle(encrypted)
            batch = listen._channel(cut, hz, path, "dmr", "mp3", listen.Dsd(), None, database=True)
            full = attempt in (0, 3)
            batch.calls.append(
                {
                    "mode": "dmr",
                    "utc": (start + timedelta(seconds=1)).isoformat(),
                    "frequency_hz": hz,
                    "source": "7",
                    "destination": "3",
                    "slot": 1,
                    "seconds": 1.0 if full else 0.5,
                    "file": "test.mp3",
                    "status": "audio",
                }
            )
            overlap = dict(
                batch.calls[-1],
                source="8",
                destination="4",
                slot=2,
                seconds=1.0,
                utc=(start + timedelta(seconds=1.5)).isoformat(),
            )
            if attempt == 0:
                clean.append((cut.recording(), f"{k}/other", vars(listen.Batch(calls=[overlap]))))
            replay.append((cut.recording(), f"{k}/other", vars(listen.Batch(calls=[overlap]))))
            if attempt == 0:
                batch.positions = [
                    {
                        "utc": (start + timedelta(seconds=t)).isoformat(),
                        "format": "dmr-gps",
                        "frequency_hz": hz,
                        "latitude": 0,
                        "longitude": 0,
                    }
                    for t in (1.25, 1.75, 2.25)
                ]
                replay.insert(
                    0,
                    (
                        cut.recording(),
                        f"{k}/position",
                        vars(listen.Batch(positions=batch.positions)),
                    ),
                )
            batch.messages = list(messages if attempt % 2 == 0 else [])
            rng.shuffle(batch.messages)
            batch.data_saved = attempt % 2 == 0
            job = (cut.recording(), f"{k}/{attempt}", vars(batch))
            if attempt == 0:
                clean.append(job)
            replay.append((job[0], job[1], dict(job[2], positions=[])))
    rng.shuffle(replay)
    replay.sort(key=lambda job: not job[2]["positions"])

    def simulate(name, jobs, workers):
        dbfile = tmp_path / name

        def write(job):
            with listen_store.run(dbfile, {}) as writer:
                listen_store.save_batch(writer, tmp_path, *job)

        with ThreadPoolExecutor(workers) as pool:
            list(pool.map(write, jobs))
        with closing(sqlite3.connect(dbfile)) as db:
            calls = db.execute(
                "select path,status,source,destination,c.seconds from calls c join recordings r on c.recording=r.id"
            ).fetchall()
            messages = db.execute(
                "select path,text from messages m join recordings r on m.recording=r.id where text is not null"
            ).fetchall()
            links = db.execute(
                "select c.source,count(*) from positions p left join calls c on p.call=c.id group by c.source"
            ).fetchall()
            assert dict(links) == {None: 5, "7": 5, "8": 5}
            assert len(calls) == len(expected_calls) and set(calls) == expected_calls
            assert len(messages) == len(expected_messages) and set(messages) == expected_messages
            assert db.execute("select count(*) from runs where result='ok'").fetchone() == (
                len(jobs),
            )
            return [sorted(db.execute("select event_key from " + t)) for t in ("calls", "messages")]

    assert simulate("clean.db", clean, 1) == simulate(
        "replay.db", replay + [job for job in replay if not job[2]["positions"]], 5
    )


def test_aprs_reuses_legacy_checkpoint(tmp_path, monkeypatch):
    import hashlib
    from datetime import UTC, datetime

    from airsweeper import listen

    source = tmp_path / "invented.iq"
    source.touch()
    hz = 440_000_000
    start = datetime(2025, 1, 1, tzinfo=UTC)
    cut = listen.Cut(
        source,
        start,
        48000,
        hz,
        48000,
        "cf32_le",
        1.0,
        0,
        4800,
        (),
        "test",
        source_samples=9600,
    )
    # Freeze the loose export key as it was before recording metadata was added.
    out = tmp_path / "old"
    out.mkdir(mode=0o700)
    info = source.stat()
    legacy = f"Cut(data={source!r}, start={start!r}, rate=48000, centre={hz}, width=48000, datatype='cf32_le', scale=1.0, first=0, stop=4800, frames=(), receiver='test')"
    key = hashlib.sha256(
        f"({legacy}, {info.st_size}, {info.st_mtime_ns}, {hz}, 'aprs', 'mp3')".encode()
    ).hexdigest()
    (out / listen.STATE).write_text(json.dumps([key, [], [], []]) + "\n")

    def find_aprs(*_, report, unreadable, required_width, **_settings):
        assert required_width == 0
        return [(cut, [hz])]

    monkeypatch.setattr(listen, "find", find_aprs)
    monkeypatch.setattr(listen, "extract", lambda *_: pytest.fail("repeated old checkpoint"))
    for _ in range(2):
        listen.listen(listen.Folder(tmp_path), [], out, [hz], "aprs", "mp3", None, None)
    assert len((out / listen.STATE).read_text().splitlines()) == 1


def test_unindexed_protected_pair_upgrade(tmp_path):
    recording = {"path": "generated"}
    row = {
        "mode": "test",
        "utc": "2025-01-01T00:00:00Z",
        "frequency_hz": 1000,
        "encrypted": True,
        "status": "encrypted-skip",
        "slot": 1,
        "source": "1",
        "destination": "2",
    }
    with listen_store.run(tmp_path / "out.db", {}) as (db, run):
        listen_store.write(db, run, tmp_path, [("calls", row)], recording)
        with db:
            db.execute(
                "UPDATE calls SET event_key='legacy',fields=json_remove(fields,'$.event_index')"
            )
        for _ in range(2):
            listen_store.write(
                db,
                run,
                tmp_path,
                [
                    ("calls", dict(row, destination="3")),
                    ("calls", row),
                    ("calls", dict(row, event_index=4)),
                ],
                recording,
            )
        assert db.execute("select count(*) from calls").fetchone()[0] == 3


def test_position_relinks_on_call_change(tmp_path):
    recording = {"path": "a"}
    row = {"utc": "2025-01-01T00:00:00Z", "frequency_hz": 10, "mode": "example", "sample_offset": 3}
    with listen_store.run(tmp_path / "out.db", {}) as (db, r):

        def add(kind, item):
            listen_store.write(db, r, tmp_path, [(kind, item)], recording)

        def link():
            return db.execute("select call from positions").fetchone()[0]

        add("positions", dict(row, passed=True, check="test", latitude=0, longitude=0))
        call = dict(row, file="a.mp3", seconds=2, status="audio")
        add("calls", dict(call, slot=1))
        first = link()
        assert first is not None
        add("calls", dict(call, slot=2))
        assert link() is None
        db.execute("delete from calls where slot=2")
        assert link() == first
        db.execute("update calls set encrypted=1")
        assert link() is None


def test_failed_read_survives_interrupted_repair(tmp_path):
    with listen_store.run(tmp_path / "repair.db", {}) as state:
        db, _ = state
        with db:
            db.execute("INSERT INTO progress VALUES ('input:bad', '{}')")
            db.execute("""CREATE TRIGGER interrupted BEFORE INSERT ON progress
                BEGIN SELECT RAISE(ABORT, 'interrupted'); END""")
        batch = {"messages": [], "calls": [], "positions": []}
        with pytest.raises(sqlite3.IntegrityError, match="interrupted"):
            listen_store.save_batch(
                state, tmp_path, {"path": "made-up"}, "retry", batch, clear_fault="input:bad"
            )
        assert [r[0] for r in db.execute("SELECT key FROM progress")] == ["input:bad"]
        db.execute("DROP TRIGGER interrupted")
        listen_store.save_batch(
            state, tmp_path, {"path": "made-up"}, "retry", batch, clear_fault="input:bad"
        )
        assert [r[0] for r in db.execute("SELECT key FROM progress")] == ["retry"]


def test_checked_dmr_position_sources(tmp_path):
    row = {"utc": "2025-01-01T00:00:00Z", "frequency_hz": 1000, "latitude": 0, "longitude": 0}
    with listen_store.run(tmp_path / "db", {}) as store:
        listen_store.save_batch(
            store,
            tmp_path,
            {"path": "test"},
            "demo",
            {
                "messages": [],
                "calls": [],
                "positions": [dict(row, format=f) for f in ("dmr-udt", "dmr-lip")],
            },
        )
        assert [
            tuple(r)
            for r in store[0].execute(
                "select format,check_kind from positions p join messages m on m.id=p.message order by format"
            )
        ] == [("dmr-lip", "USBD CRC-16"), ("dmr-udt", "UDT CRC-16")]


@pytest.mark.parametrize("packet_first", [True, False])
def test_voice_and_packet_readers_keep_one_dmr_fix_with_its_sender(tmp_path, packet_first):
    place = {"latitude": 1.25, "longitude": -2.5}
    heard = {
        "utc": "2025-01-01T00:00:05Z",
        "sample_offset": 5000,
        "frequency_hz": 440000000,
        "mode": "dmr-lrrp",
        "passed": True,
        "check": "example",
        **place,
        "decoded": {**place, "colour": 1, "source": 7, "speed_kmh": 36.0, "course_deg": 90},
    }
    # The voice program gives only the start of the transmission and no radio.
    plain = {
        "utc": "2025-01-01T00:00:01Z",
        "frequency_hz": 440000000,
        "mode": "dmr-lrrp",
        "passed": True,
        "check": "example",
        "time_basis": "range",
        "time_window_s": 6.0,
        **place,
    }
    beside = dict(heard, frequency_hz=440012500)
    later = dict(heard, utc="2025-01-01T00:01:05Z", sample_offset=65000)
    other = dict(plain, latitude=1.5)
    rows = [heard, plain] if packet_first else [plain, heard]
    with listen_store.run(tmp_path / "db", {}) as (db, run):
        for row in (*rows, beside, later, other):
            listen_store.write(db, run, tmp_path, [("positions", row)], {"path": "test"})
        saved = db.execute(
            """select p.latitude,p.speed,p.course,json_extract(m.fields,'$.decoded.source'),m.utc
            from positions p join messages m on m.id=p.message order by p.latitude,m.utc"""
        ).fetchall()
    assert [tuple(row)[:4] for row in saved] == [
        (1.25, 36.0, 90.0, 7),
        (1.25, 36.0, 90.0, 7),
        (1.5, None, None, None),
    ]


@pytest.mark.parametrize("packet_first", [True, False])
def test_a_parked_radio_keeps_reports_from_separate_transmissions(tmp_path, packet_first):
    place = {"latitude": 1.25, "longitude": -2.5}
    row = {
        "frequency_hz": 440000000,
        "mode": "dmr-lrrp",
        "passed": True,
        "check": "example",
        **place,
    }
    heard = {
        **row,
        "utc": "2025-01-01T00:00:05Z",
        "sample_offset": 5000,
        "decoded": {**place, "colour": 1, "source": 7},
    }
    window = {"time_basis": "range", "time_window_s": 6.0}
    hour_later = {**row, **window, "utc": "2025-01-01T01:00:01Z"}
    just_before = {**row, **window, "utc": "2024-12-31T23:59:50Z"}
    rows = [heard, hour_later, just_before]
    with listen_store.run(tmp_path / "db", {}) as (db, run):
        for item in rows if packet_first else rows[::-1]:
            listen_store.write(db, run, tmp_path, [("positions", item)], {"path": "test"})
        assert db.execute("select count(*) from positions").fetchone()[0] == 3


_PACKET = {
    "utc": "2025-01-01T00:00:05Z",
    "sample_offset": 5000,
    "frequency_hz": 440000000,
    "format": "dmr-lrrp",
    "latitude": 1.25,
    "longitude": -2.5,
    "colour": 1,
    "slot": 1,
    "source": 7,
    "destination": 9,
    "request_id": "01",
    "fix_time": "2025-01-01T00:00:04Z",
    "speed_kmh": 36.0,
}
# The voice program gives the place and the transmission, from 1 s to 7 s here.
_VOICE = {k: _PACKET[k] for k in ("frequency_hz", "format", "latitude", "longitude")} | {
    "utc": "2025-01-01T00:00:01Z",
    "time_basis": "range",
    "time_window_s": 6.0,
}
_BESIDE = {"frequency_hz": 440012500}


@pytest.mark.parametrize(
    ("first", "change", "same"),
    [
        (_PACKET, _BESIDE, True),
        (_PACKET, _BESIDE | {"utc": "2025-01-01T00:00:05.015Z", "sample_offset": 5015}, True),
        (_PACKET, _BESIDE | {"utc": "2025-01-01T00:00:05.060Z", "sample_offset": 5060}, False),
        (_PACKET, {"frequency_hz": 440025000}, False),
        *(
            (_PACKET, _BESIDE | change, False)
            for change in (
                {"colour": 2},
                {"slot": 2},
                {"slot": None},
                {"source": 8},
                {"destination": 10},
                {"request_id": "02"},
                {"fix_time": "2025-01-01T00:00:03Z"},
                {"speed_kmh": 37.0},
                {"frame_hex": "01"},
                {"format": "dmr-gps"},
                {"latitude": 1.2501},
            )
        ),
        (_VOICE, _PACKET, True),
        (_VOICE, _PACKET | _BESIDE, False),
        (_VOICE, _PACKET | {"utc": "2025-01-01T00:00:09Z"}, False),
        (_VOICE, _PACKET | {"format": "dmr-gps"}, False),
        (_VOICE | {"speed_kmh": 37.0}, _PACKET, False),
        (_VOICE | {"utc": _PACKET["utc"], "time_window_s": None}, _PACKET, True),
        (_VOICE, {"utc": "2025-01-01T00:00:02Z"}, False),
    ],
)
@pytest.mark.parametrize("swap", [False, True])
def test_only_one_transmission_makes_one_dmr_position(tmp_path, first, change, same, swap):
    rows = [first, {**first, **change}][:: -1 if swap else 1]
    with listen_store.run(tmp_path / "db", {}) as state:
        for window, row in zip("ab", rows, strict=True):
            batch = {"calls": [], "positions": [row], "messages": []}
            listen_store.save_batch(
                state, tmp_path, {"path": "made-up"}, f"window:{window}:v1", batch
            )
        saved = state[0].execute(
            "select m.fields from positions p join messages m on m.id=p.message"
        )
        saved = [json.loads(row[0]) for row in saved]
        owners = state[0].execute("select count(distinct checkpoint) from listen_rows").fetchone()
    assert len(saved) == (1 if same else 2)
    assert owners[0] == 2
    if same:
        assert saved[0]["source"] == 7


@pytest.mark.parametrize("kinds", [("packet", "voice"), ("voice", "packet"), ("packet", "beside")])
@pytest.mark.parametrize("replaced", ["a", "b"])
def test_neighbouring_windows_both_own_their_shared_dmr_fix(tmp_path, kinds, replaced):
    place = {"format": "dmr-lrrp", "latitude": 1.25, "longitude": -2.5}
    packet = {
        **place,
        "utc": "2025-01-01T00:00:05Z",
        "sample_offset": 5000,
        "frequency_hz": 440000000,
        "colour": 1,
        "source": 7,
    }
    rows = {
        "packet": packet,
        "beside": {**packet, "frequency_hz": 440012500},
        "voice": {
            **place,
            "utc": "2025-01-01T00:00:01Z",
            "frequency_hz": 440000000,
            "time_basis": "range",
            "time_window_s": 6.0,
        },
    }
    with listen_store.run(tmp_path / "db", {}) as state:

        def save(checkpoint, *positions):
            batch = {"calls": [], "positions": list(positions), "messages": []}
            listen_store.save_batch(state, tmp_path, {"path": "made-up"}, checkpoint, batch)

        def count():
            return [
                state[0].execute(f"select count(*) from {table}").fetchone()[0]
                for table in ("positions", "messages")
            ]

        for window, kind in zip("ab", kinds, strict=True):
            save(f"window:{window}:v1", rows[kind])
        assert count() == [1, 1]
        # The other window's saved result still holds the fix.
        save(f"window:{replaced}:v2")
        assert count() == [1, 1]
        save(f"window:{'b' if replaced == 'a' else 'a'}:v2")
        assert count() == [0, 0]


@pytest.mark.parametrize("mode", ["ax25", "il2p", "fx25", "aprs"])
@pytest.mark.parametrize("fix_first", [False, True])
@pytest.mark.parametrize("shifted", [False, True])
def test_packet_fix_replay(tmp_path, mode, fix_first, shifted):
    from airsweeper.synth.hdlc import ax25

    raw = ax25("APZTST", "TEST1", 3, 240, b"!/NN!!NN!!-  !")
    message = {
        "frequency_hz": 440000000,
        "mode": mode,
        "sample_offset": 48000,
        "utc": "2026-01-01T00:00:01Z",
        "decoded": {"frame_hex": raw.hex()},
        "passed": True,
        "check": "AX.25 FCS",
    }
    fix = {
        **message,
        "sample_offset": 48048 if shifted else message["sample_offset"],
        "utc": "2026-01-01T00:00:01.001Z" if shifted else message["utc"],
        "format": "aprs",
        "latitude": 0.0,
        "longitude": 0.0,
        "decoded": {**message["decoded"], "report": {"kind": "position"}},
    }
    with listen_store.run(tmp_path / "db", {}) as state:
        db, _ = state

        def save(key, row):
            batch = {"messages": [], "positions": [], "calls": []}
            batch["positions" if "format" in row else "messages"].append(row)
            listen_store.save_batch(state, tmp_path, {"path": "example"}, key, batch)

        def identity():
            (saved,) = db.execute(
                """SELECT id,event_key,utc,json_extract(fields,'$.utc'),
                json_extract(fields,'$.sample_offset') FROM messages"""
            ).fetchall()
            return tuple(saved)

        first, second = (fix, message) if fix_first else (message, fix)
        save("window:a:v1", first)
        original = identity()
        save("window:b:v1", second)
        assert identity() == original
        assert db.execute("SELECT count(*) FROM positions").fetchone()[0] == 1, (
            "missing replayed fix"
        )
        # A further timing phase may carry a refined fix, but is not a new event.
        save(
            "window:c:v1",
            dict(
                fix,
                sample_offset=48096,
                utc="2026-01-01T00:00:01.002Z",
                decoded={**fix["decoded"], "altitude_m": 15},
            ),
        )
        assert identity() == original
        (position,) = db.execute(
            "SELECT message,latitude,longitude,altitude FROM positions"
        ).fetchall()
        assert tuple(position) == (original[0], 0.0, 0.0, 15)
        assert (
            db.execute(
                "SELECT json_extract(fields,'$.decoded.report.kind') FROM messages"
            ).fetchone()[0]
            == "position"
        )
        assert (
            db.execute(
                "SELECT count(*) FROM listen_rows WHERE event_key=?", (original[1],)
            ).fetchone()[0]
            == 3
        )
        save("window:d:v1", dict(fix, sample_offset=48480, utc="2026-01-01T00:00:01.010Z"))
        assert db.execute("SELECT count(*) FROM positions").fetchone()[0] == 2


@pytest.mark.parametrize("mode", ["pocsag", "flex"])
def test_packet_fix_replay_does_not_merge_distinct_pages(tmp_path, mode):
    page = {
        "frequency_hz": 440000000,
        "mode": mode,
        "sample_offset": 48000,
        "utc": "2026-01-01T00:00:01Z",
        "event_index": "example:0",
        "passed": True,
        "check": "synthetic",
    }
    replay = dict(page, sample_offset=48048, utc="2026-01-01T00:00:01.001Z")
    with listen_store.run(tmp_path / "db", {}) as (db, run):
        rows = [("messages", row) for row in (page, replay, dict(replay, event_index="example:1"))]
        listen_store.write(db, run, tmp_path, rows, {"path": "example"})
        saved = db.execute(
            "SELECT json_extract(fields,'$.sample_offset') FROM messages ORDER BY id"
        )
        assert [row[0] for row in saved] == [48000, 48048]
        assert not db.execute("SELECT 1 FROM positions").fetchone()


def test_changed_window_preserves_shared_rows_and_rollback(tmp_path):
    from airsweeper import listen_store as store

    first = {
        "frequency_hz": 440000000,
        "mode": "ax25",
        "sample_offset": 100,
        "utc": "2026-01-01T00:00:00Z",
        "decoded": {"frame_hex": "01"},
        "passed": True,
        "check": "example",
    }
    second = {**first, "decoded": {"frame_hex": "02"}}
    with store.run(tmp_path / "shared.db", {}) as state:
        db, _ = state

        def save(checkpoint, *messages):
            store.save_batch(
                state,
                tmp_path,
                {"path": "generated"},
                checkpoint,
                {"calls": [], "positions": [], "messages": list(messages)},
            )

        save("window:a:v1", first, second)
        save("window:b:v1", second)
        with pytest.raises(ValueError, match="unchecked"):
            save("window:a:v2", {**first, "passed": False})
        assert db.execute("select count(*) from messages").fetchone()[0] == 2
        save("window:a:v2")
        assert [row[0] for row in db.execute("select hex(raw) from messages")] == ["02"]
        save("window:b:v2")
        assert db.execute("select count(*) from messages").fetchone()[0] == 0
