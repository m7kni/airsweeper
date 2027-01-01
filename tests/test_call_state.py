"""Invented receiver metadata. Files are empty placeholders throughout."""

import json
import os
import random
import sqlite3
from contextlib import closing

import pytest

from airsweeper import cli, listen_conversations, listen_store
from airsweeper.listen import decoder
from airsweeper.listen.sync import RATE, Transmission

HZ = 440000000


def reading(radio, ms, slot, marked=False, *, available=True, **kwargs):
    return {
        "mode": "dmr",
        "frequency_hz": HZ,
        "seconds": 2,
        "source": "left",
        "recording": f"take{radio}",
        "receiver": f"receiver{radio}",
        "utc": f"2026-01-01T00:00:00.{ms:03d}Z",
        "slot": slot,
        "event_index": 0,
        "encrypted": marked,
        "status": "encrypted-skip" if marked else "audio" if available else "unknown",
        "file": "placeholder.mp3" if available and not marked else "",
        **kwargs,
    }


def put(db, run, folder, rows):
    listen_store.write(db, run, folder, [("calls", row) for row in rows])


def membership(db):
    return [
        tuple(r)
        for r in db.execute("""SELECT c.event_key,m.conversation,p.event_key,m.ordinal,m.gap_seconds
        FROM calls c JOIN conversation_members m ON m.call=c.id LEFT JOIN calls p ON m.copy_of=p.id
        ORDER BY c.event_key""")
    ]


def decisions(db):
    return [
        tuple(r)
        for r in db.execute("""SELECT c.event_key,o.encrypted,o.available,o.restricted
            FROM calls c JOIN call_observations o ON o.call=c.id ORDER BY c.event_key""")
    ]


def fresh(folder, rows, *, include_decisions=False):
    with listen_store.run(folder / "listen.db", {}) as (db, run):
        put(db, run, folder.parent, rows)
        listen_conversations.rebuild(db)
        return (membership(db), decisions(db)) if include_decisions else membership(db)


def test_receiver_catalogue(tmp_path):
    rows = [reading(0, 0, 1), reading(1, 90, None, True), reading(2, 180, 2)]
    with listen_store.run(tmp_path / "all.db", {}) as (db, run):
        put(db, run, tmp_path, rows)
        assert listen_conversations.rebuild(db)["copies"] == 1
        assert [
            tuple(r) for r in db.execute("SELECT encrypted,mp3 IS NULL FROM calls ORDER BY utc")
        ] == [(1, 0), (1, 1), (0, 0)]
        put(db, run, tmp_path, [dict(rows[0], seconds=1)])
        listen_conversations.rebuild(db)
        assert membership(db) == fresh(tmp_path / "short", [*rows, dict(rows[0], seconds=1)])
        assert db.execute("SELECT seconds FROM calls WHERE id=1").fetchone()[0] == 2
        db.execute("DELETE FROM calls WHERE id=2")
        listen_conversations.rebuild(db)
        assert membership(db) == fresh(tmp_path / "alone", rows[::2])
        # Same receiver and time again but now with a known slot.
        replacement = reading(1, 90, 1)
        put(db, run, tmp_path, [replacement])
        listen_conversations.rebuild(db)
        assert membership(db) == fresh(tmp_path / "again", [*rows[::2], replacement])
        assert db.execute("SELECT mp3 FROM calls WHERE id=1").fetchone()[0] == str(
            tmp_path / "placeholder.mp3"
        )


def test_random_catalogues(tmp_path):
    rng = random.Random(31)
    for trial in range(16):
        rows = [reading(0, 0, 1), reading(1, 90, None, True), reading(2, 95, 2)]
        for i in range(8):
            rows.append(
                reading(
                    i % 4,
                    rng.choice([0, 50, 90, 180]),
                    rng.choice([None, 1, 2]),
                    rng.choice([False, True]),
                    available=rng.choice([False, True]),
                    seconds=rng.choice([1, 2, 4]),
                    frequency_hz=HZ + 400 * (1 + i // 4),
                )
            )
        rows.append(reading(4, 0, None, frequency_hz=HZ + 20000))
        folder = tmp_path / str(trial)
        folder.mkdir(mode=0o700)
        expected = fresh(folder / "fresh", rows, include_decisions=True)
        remaining = [r for r in rows if not r["encrypted"]]
        after = fresh(folder / "after", remaining, include_decisions=True)
        for n in range(2):
            rng.shuffle(rows)
            with listen_store.run(folder / f"trial{n}.db", {}) as (db, run):
                for row in rows:
                    put(db, run, folder, [row])
                    listen_conversations.rebuild(db)
                for _ in range(2):
                    assert (membership(db), decisions(db)) == expected
                    listen_conversations.rebuild(db)
                assert tuple(
                    db.execute(
                        "SELECT encrypted,mp3 IS NOT NULL FROM calls WHERE frequency_hz=?",
                        (HZ + 20000,),
                    ).fetchone()
                ) == (0, 1)
                for row in rows:
                    if row["encrypted"]:
                        db.execute(
                            "DELETE FROM calls WHERE frequency_hz=? AND recording=(SELECT id FROM recordings WHERE radio=?)",
                            (row["frequency_hz"], row["receiver"]),
                        )
                listen_conversations.rebuild(db)
                assert (membership(db), decisions(db)) == after


@pytest.mark.parametrize("marked", [False, True])
def test_receiver_cli(tmp_path, marked):
    path = tmp_path / "listen.db"
    original = tmp_path / "placeholder.mp3"
    original.touch()
    rows = [
        reading(0, 0, None),
        reading(1, 10, 1, marked, destination="group", group=True, colour=3),
        reading(2, 20, 1),
        reading(3, 30, 2),
    ]
    (tmp_path / "calls.jsonl").write_text("".join(json.dumps(row) + "\n" for row in rows))
    assert cli.main(["listen", "import", str(tmp_path), "--database", str(path)]) == 0
    for _ in range(2):
        assert cli.main(["listen", "conversations", "--database", str(path)]) == 0
        with closing(sqlite3.connect(path)) as db:
            records = db.execute("""SELECT coalesce(m.copy_of,c.id),c.encrypted,c.mp3,c.fields
                FROM calls c JOIN conversation_members m ON m.call=c.id ORDER BY c.utc""").fetchall()
        assert records[0][0] == records[1][0] == records[2][0] != records[3][0]
        for i, (_, encrypted, name, fields) in enumerate(records):
            expected = marked and i != 3
            stored = json.loads(fields)
            assert bool(encrypted) == expected
            assert (name is None) == (marked and i == 1)
            assert stored["encrypted"] is (marked and i == 1)
            assert bool(stored.get("file")) == (i != 1 or not marked)
        assert original.exists()


@pytest.mark.parametrize("ms,linked", [(95, True), (180, False), (450, False)])
def test_tuning_time(tmp_path, ms, linked):
    rows = [
        reading(0, 0, 1),
        reading(1, 90, 1, True),
        reading(1, ms, 1, True, frequency_hz=HZ + 400, snr_db=20),
    ]
    with listen_store.run(tmp_path / "listen.db", {}) as (db, run):
        put(db, run, tmp_path, rows)
        assert listen_conversations.rebuild(db)["copies"] == 1 + linked
        assert tuple(
            db.execute("SELECT encrypted,mp3 IS NULL FROM calls WHERE id=1").fetchone()
        ) == (linked, False)


@pytest.mark.parametrize(
    "long,short,linked", [(None, 2, False), (2, None, False), (None, 1, True), (None, None, True)]
)
@pytest.mark.parametrize("marked", [0, 1])
def test_tuning_slots(tmp_path, long, short, linked, marked):
    rows = [
        reading(0, 0, long, marked == 0),
        reading(0, 0, short, marked == 0, frequency_hz=HZ + 400, seconds=1),
        reading(1, 0, 1, marked == 1),
    ]
    with listen_store.run(tmp_path / "listen.db", {}) as (db, run):
        put(db, run, tmp_path, rows)
        assert listen_conversations.rebuild(db)["copies"] == 1 + linked
        assert [r[0] for r in db.execute("SELECT encrypted FROM calls ORDER BY id")] == [
            linked or radio == marked for radio in (0, 0, 1)
        ]


def test_receiver_retries(tmp_path):
    rows = [
        reading(0, 0, 1, available=False),
        reading(0, 180, None, True, seconds=4),
        reading(1, 90, None, True),
        reading(2, 95, 2, available=False),
    ]
    with listen_store.run(tmp_path / "listen.db", {}) as (db, run):
        put(db, run, tmp_path, rows)
        for _ in range(3):
            listen_conversations.rebuild(db)
            assert [r[0] for r in db.execute("SELECT encrypted FROM calls ORDER BY utc")] == [
                1,
                1,
                0,
                1,
            ]


@pytest.mark.parametrize("reuse", [False, True])
def test_receiver_observations(tmp_path, reuse):
    path = tmp_path / "listen.db"
    with listen_store.run(path, {}) as (db, run):
        put(db, run, tmp_path, [reading(0, 0, 1, True), reading(1, 10, 1)])
        listen_conversations.rebuild(db)

        def observed():
            return [
                tuple(r)
                for r in db.execute(
                    "SELECT call,encrypted,available,restricted FROM call_observations ORDER BY call"
                )
            ]

        assert observed() == [(1, 1, 0, 1), (2, 0, 1, 1)]
        db.execute("DELETE FROM calls WHERE id=1")
        listen_conversations.rebuild(db)
        assert observed() == [(2, 0, 1, 0)]
        # The clear observation is restored once the encrypted copy is gone.
        put(db, run, tmp_path, [reading(1, 10, 1)])
        listen_conversations.rebuild(db)
        assert observed() == [(2, 0, 1, 0)]
        assert tuple(db.execute("SELECT encrypted,mp3 FROM calls").fetchone()) == (
            0,
            str(tmp_path / "placeholder.mp3"),
        )
        if reuse:
            db.execute("DELETE FROM calls")
            assert observed() == []
        put(db, run, tmp_path, [reading(1, 10, 1, True)])
        listen_conversations.rebuild(db)
        assert observed() == [(1 if reuse else 2, 1, 0, 1)]
        assert not db.execute("PRAGMA foreign_key_check").fetchall()


@pytest.mark.parametrize(
    "missing", ["DROP TABLE call_observations", "DELETE FROM call_observations"]
)
def test_reload(tmp_path, missing, capsys):
    path = tmp_path / "listen.db"
    with listen_store.run(path, {}) as (db, run):
        put(db, run, tmp_path, [reading(0, 0, 1)])
    with closing(sqlite3.connect(path)) as db, db:
        db.execute(missing)
    with pytest.raises(SystemExit):
        cli.main(["listen", "conversations", "--database", str(path)])
    assert "reload" in capsys.readouterr().err


@pytest.mark.parametrize(
    "slots,marked,kept",
    [
        ([1, 2], 1, [False, True]),
        ([1, 2], 2, [True, False]),
        ([1, 2], None, [False, False]),
        ([1, 2, 2], 2, [True, True, True]),
    ],
)
def test_slot_placeholders(tmp_path, monkeypatch, slots, marked, kept):
    folder = tmp_path / "calls"
    folder.mkdir()
    files = [folder / f"{i}_TGT_1_SRC_2.wav" for i in range(len(slots))]
    for i, path in enumerate(files, 1):
        path.touch()
        os.utime(path, (i, i))
    monkeypatch.setattr(decoder, "_length", lambda _: 1)
    (tmp_path / "diagnostics").write_text("".join(f"SLOT {s} TGT=1 SRC=2\n" for s in slots))
    suffix = f" Slot {marked};" if marked else ""
    (tmp_path / "events").write_text(f"TGT: 1; SRC: 2; ENC;{suffix}")
    calls, _ = decoder.Dsd().read(tmp_path, Transmission(0, 8 * RATE, 0, "dmr"))
    assert [p.exists() for p in files] == kept
    assert [c.wav for c in calls[: len(files)]] == [p if p.exists() else None for p in files]
    if all(kept):
        assert calls[-1].encrypted and calls[-1].basis == "range"


@pytest.fixture
def played(monkeypatch):
    """Record the CLI's FFmpeg inputs without reading or writing any media."""
    inputs = []

    def placeholder(command, *, stdout, **kwargs):
        assert command[0] == "ffmpeg"
        assert command[command.index("-i") + 1] == "pipe:0"
        assert command[command.index("-protocol_whitelist") + 1] == "pipe"
        if command[command.index("-f") + 1] == "mp3":
            inputs.append(kwargs["stdin"].name)
            stdout.seek(1)  # Indicate progress without writing content.

    monkeypatch.setattr(listen_conversations.diagnostics, "run_program", placeholder)
    return inputs


def test_receiver_playback(tmp_path, played):
    path = tmp_path / "listen.db"
    primary = reading(0, 0, 1, snr_db=30, file="first.mp3")
    sibling = reading(2, 20, 1, snr_db=10, file="second.mp3")
    for row in (primary, sibling):
        (tmp_path / row["file"]).touch()
    with listen_store.run(path, {}) as (db, run):
        put(db, run, tmp_path, [primary, reading(1, 10, 1, True)])
        listen_conversations.rebuild(db)
        db.execute("DELETE FROM calls WHERE id=2")
        put(db, run, tmp_path, [sibling])
    with closing(sqlite3.connect(path)) as db:
        (key,) = db.execute("SELECT id FROM conversations").fetchone()
        before = membership(db), decisions(db)
        assert db.execute("""SELECT m.copy_of,c.mp3 FROM conversation_members m
            JOIN calls c ON c.id=m.call ORDER BY m.ordinal""").fetchall() == [
            (None, str(tmp_path / "first.mp3")),
            (1, str(tmp_path / "second.mp3")),
        ]
    output = tmp_path / "joined.mp3"
    assert (
        cli.main(
            [
                "listen",
                "conversations",
                "--database",
                str(path),
                "--play",
                key,
                "--output",
                str(output),
            ]
        )
        == 0
    )
    assert played == [str(tmp_path / "first.mp3")]
    with closing(sqlite3.connect(path)) as db:
        assert (membership(db), decisions(db)) == before
        assert db.execute("SELECT mp3 FROM calls WHERE id=1").fetchone() == (
            str(tmp_path / "first.mp3"),
        )


@pytest.mark.parametrize(
    "change",
    [
        "DELETE FROM call_observations WHERE call=2",
        "UPDATE call_observations SET restricted=1 WHERE call=2",
    ],
)
def test_playback_requires_current_group(tmp_path, played, change):
    path = tmp_path / "listen.db"
    (tmp_path / "placeholder.mp3").touch()
    with listen_store.run(path, {}) as (db, run):
        put(db, run, tmp_path, [reading(0, 0, 1), reading(1, 10, 1)])
    with closing(sqlite3.connect(path)) as db, db:
        (key,) = db.execute("SELECT id FROM conversations").fetchone()
        db.execute(change)
    with pytest.raises(SystemExit):
        cli.main(
            [
                "listen",
                "conversations",
                "--database",
                str(path),
                "--play",
                key,
                "--output",
                str(tmp_path / "out.mp3"),
            ]
        )
    assert played == []


def test_random_playback(tmp_path, played):
    rng = random.Random(73)
    for trial in range(18):
        path = tmp_path / f"store{trial}.db"
        rows = [
            reading(i, i * 10, 1, snr_db=30 - i, file=f"part{i}.mp3")
            for i in range(rng.randint(2, 6))
        ]
        for row in rows:
            (tmp_path / row["file"]).touch()
        early = rng.randrange(1, len(rows))
        state = trial % 3
        with listen_store.run(path, {}) as (db, run):
            first = rows[:early]
            if state:
                first.append(reading(9, 70, 1, True))
            rng.shuffle(first)
            put(db, run, tmp_path, first)
            listen_conversations.rebuild(db)
            if state == 1:
                db.execute(
                    "DELETE FROM calls WHERE id IN (SELECT call FROM call_observations WHERE encrypted)"
                )
            later = [*rows[early:], reading(8, 60, 2, snr_db=40, file="other.mp3")]
            rng.shuffle(later)
            put(db, run, tmp_path, later)
            listen_conversations.rebuild(db)
        with closing(sqlite3.connect(path)) as db:
            (key,) = db.execute("""SELECT m.conversation FROM conversation_members m
                JOIN calls c ON m.call=c.id WHERE c.slot=1 AND m.copy_of IS NULL""").fetchone()
        args = [
            "listen",
            "conversations",
            "--database",
            str(path),
            "--play",
            key,
            "--output",
            str(tmp_path / f"out{trial}.mp3"),
        ]
        played.clear()
        if state == 2:
            with pytest.raises(SystemExit):
                cli.main(args)
            assert played == []
        else:
            assert cli.main(args) == 0
            assert played == [str(tmp_path / rows[0]["file"])]


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("same_recording", [False, True])
def test_receiver_route(tmp_path, played, reverse, same_recording):
    path = tmp_path / "listen.db"
    group = {"destination": "team", "group": True}
    strong = reading(0, 0, 1, snr_db=30, file="strong.mp3")
    detail = reading(
        0 if same_recording else 1,
        10,
        1,
        snr_db=5,
        file="detail.mp3",
        frequency_hz=HZ + 400 if same_recording else HZ,
        **group,
    )
    reply = reading(2, 0, 1, available=False, source="right", utc="2026-01-01T00:00:03Z", **group)
    for row in strong, detail:
        (tmp_path / row["file"]).touch()
    with listen_store.run(path, {}) as (db, run):
        rows = [strong, detail, reply]
        for row in reversed(rows) if reverse else rows:
            put(db, run, tmp_path, [row])
            listen_conversations.rebuild(db)
        assert membership(db) == fresh(tmp_path / "fresh", rows)
        assert db.execute("SELECT count(*) FROM conversations").fetchone()[0] == 1
        key, reason = db.execute("SELECT id,reason FROM conversations").fetchone()
        assert reason == "group"
        assert [
            tuple(r)
            for r in db.execute("""SELECT m.copy_of IS NULL, m.gap_seconds
            FROM conversation_members m ORDER BY m.ordinal""")
        ] == [(1, 0), (0, 0), (1, 1 if same_recording else 0.99)]
    args = ["listen", "conversations", "--database", str(path)]
    assert cli.main(args) == 0
    assert cli.main([*args, "--play", key, "--output", str(tmp_path / "out.mp3")]) == 0
    assert played == [str(tmp_path / "strong.mp3")]
    with listen_store.run(path, {}) as (db, _):
        db.execute("DELETE FROM calls WHERE destination IS NOT NULL AND source='left'")
        listen_conversations.rebuild(db)
        assert membership(db) == fresh(tmp_path / "after", [strong, reply])
        assert db.execute("SELECT count(*) FROM conversations").fetchone()[0] == 2


@pytest.mark.parametrize(
    "strong,detail,reply",
    [
        ({"colour": 3}, {"slot": None}, {"colour": 3}),
        ({"colour": 3}, {}, {}),
        ({"destination": "team", "group": True}, {"destination": None, "colour": 3}, {}),
        ({"system_id": "net"}, {"call_id": "turn"}, {"system_id": "net", "call_id": "turn"}),
        ({}, {}, {"destination": "other"}),
        ({}, {}, {"slot": 2}),
        ({}, {"destination": "other", "talkgroup": "team"}, {}),
        (
            {"talkgroup": "team"},
            {"group": False},
            {"source": "team", "destination": "left", "group": False},
        ),
        ({"group": True}, {"group": None}, {}),
    ],
)
def test_receiver_route_needs_one_reading(tmp_path, strong, detail, reply):
    group = {"destination": "team", "group": True}
    rows = [
        dict(reading(0, 0, 1, snr_db=30), **strong),
        dict(reading(1, 10, 1, snr_db=5, **group), **detail),
        dict(reading(2, 0, 1, source="right", utc="2026-01-01T00:00:03Z", **group), **reply),
    ]
    with listen_store.run(tmp_path / "listen.db", {}) as (db, run):
        put(db, run, tmp_path, rows)
        listen_conversations.rebuild(db)
        names = [
            r[0]
            for r in db.execute("""SELECT m.conversation FROM conversation_members m
                JOIN calls c ON c.id=m.call ORDER BY c.utc""")
        ]
        assert names[2] not in names[:2]
