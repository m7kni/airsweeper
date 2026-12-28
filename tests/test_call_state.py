"""Generated call metadata and empty decoder output placeholders."""

import json
import sqlite3
import wave
from contextlib import closing

import pytest

from airsweeper import cli, listen_conversations, listen_store
from airsweeper.listen.decoder import Dsd
from airsweeper.listen.sync import RATE, Transmission


@pytest.mark.parametrize("slot", [1, 2, None])
def test_call_state_for_two_slots(tmp_path, slot):
    folder = tmp_path / "calls"
    folder.mkdir()
    files = [folder / f"{n}_TGT_1_SRC_2.wav" for n in (1, 2)]
    for path in files:
        with wave.open(str(path), "wb") as wav:
            wav.setparams((1, 2, 8000, 0, "NONE", ""))
            wav.writeframes(bytes(16000))
    (tmp_path / "diagnostics").write_text("SLOT 1 TGT=1 SRC=2\nSLOT 2 TGT=1 SRC=2")
    suffix = f" Slot {slot};" if slot else ""
    (tmp_path / "events").write_text(f"TGT: 1; SRC: 2; ENC;{suffix}")
    calls, _ = Dsd().read(tmp_path, Transmission(0, 8 * RATE, 0, "dmr"))
    assert [p.exists() for p in files] == [slot == 2, slot == 1]
    assert [(c.slot, c.wav, bool(c.encrypted)) for c in calls] == [
        (n, path if path.exists() else None, not path.exists()) for n, path in enumerate(files, 1)
    ]


@pytest.mark.parametrize("replacement", ["upsert", "reuse"])
def test_receiver_observations_follow_source_rows(tmp_path, replacement):
    path = tmp_path / "listen.db"
    first = {
        "mode": "dmr",
        "frequency_hz": 440000000,
        "seconds": 2,
        "recording": "a",
        "receiver": "a",
        "event_index": 0,
        "utc": "2025-01-01T00:00:00Z",
        "encrypted": True,
        "status": "encrypted-skip",
    }
    second = dict(
        first, recording="b", receiver="b", encrypted=False, status="audio", file="placeholder.mp3"
    )
    with listen_store.run(path, {}) as (db, run):
        listen_store.write(db, run, tmp_path, [("calls", first), ("calls", second)])
        assert not db.execute(
            "SELECT 1 FROM sqlite_schema WHERE name='call_observations'"
        ).fetchall()
        for _ in range(2):
            listen_conversations.rebuild(db)
            assert [
                tuple(row)
                for row in db.execute("SELECT call,encrypted,available FROM call_observations")
            ] == [(2, 0, 1)]
            assert [tuple(row) for row in db.execute("SELECT encrypted,mp3 FROM calls")] == [
                (1, None),
                (1, None),
            ]
        if replacement == "reuse":
            db.execute("DELETE FROM calls WHERE id=2")
            assert not db.execute("SELECT * FROM call_observations").fetchall()
        listen_store.write(db, run, tmp_path, [("calls", dict(first, recording="b", receiver="b"))])
        assert not db.execute("SELECT * FROM call_observations").fetchall()
        assert [row[0] for row in db.execute("SELECT id FROM calls ORDER BY id")] == [1, 2]
        assert not db.execute("PRAGMA foreign_key_check").fetchall()
    assert cli.main(["listen", "conversations", "--database", str(path)]) == 0
    with closing(sqlite3.connect(path)) as db:
        assert not db.execute("SELECT * FROM call_observations").fetchall()
        assert (
            db.execute("SELECT count(*) FROM calls WHERE encrypted AND mp3 IS NULL").fetchone()[0]
            == 2
        )


@pytest.mark.parametrize("marked", [True, False])
def test_call_state_across_receivers(tmp_path, marked):
    database = tmp_path / "listen.db"
    original = tmp_path / "placeholder.mp3"
    original.touch()
    route = {"slot": 1, "colour": 3, "destination": "group", "group": True}
    with listen_store.run(database, {}) as (db, run):
        for i, details in enumerate(({}, route, {"slot": 1}, {"slot": 2})):
            flagged = marked and i == 1
            row = {
                "mode": "dmr",
                "frequency_hz": 440000000,
                "seconds": 2,
                "source": "left",
                "recording": f"take{i}",
                "receiver": f"receiver{i}",
                "utc": f"2025-01-01T00:00:00.0{i}0Z",
                "encrypted": flagged,
                "status": "encrypted-skip" if flagged else "audio",
                "file": "" if flagged else original.name,
                **details,
            }
            listen_store.write(db, run, tmp_path, [("calls", row)])
    for _ in range(2):
        assert cli.main(["listen", "conversations", "--database", str(database)]) == 0
        with closing(sqlite3.connect(database)) as db:
            rows = db.execute("""SELECT c.id,coalesce(m.copy_of,c.id),c.encrypted,c.mp3,c.fields
                FROM calls c JOIN conversation_members m ON m.call=c.id ORDER BY c.id""").fetchall()
        assert [r[0] for r in rows] == [1, 2, 3, 4]
        assert rows[0][1] == rows[1][1] == rows[2][1] != rows[3][1]
        for call, _, encrypted, path, fields in rows:
            expected = marked and call != 4
            assert bool(encrypted) == expected
            assert (path is None) == expected
            assert json.loads(fields)["encrypted"] is expected
            assert bool(json.loads(fields).get("file")) != expected
        assert original.exists()
