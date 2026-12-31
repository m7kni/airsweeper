"""Generated call events through the private writer and command."""

import json
import shutil
import sqlite3
import subprocess
from contextlib import closing

import pytest

from airsweeper import cli, listen_automatic, listen_store, listen_transcribe
from airsweeper.listen_speakers import Speakers


def _calls(folder, *events):
    path = folder / "listen.db"
    with listen_store.run(path, {}) as (db, run):
        for i, (second, fields) in enumerate(events):
            row = {
                "mode": "dmr",
                "frequency_hz": 440000000,
                "seconds": 1,
                "status": "audio",
                "recording": "a",
                "receiver": "a",
                "utc": f"2025-01-01T00:00:{second:02d}Z",
                "event_index": i,
            }
            row.update(fields)
            listen_store.write(db, run, folder, [("calls", row)])
    return ["listen", "conversations", "--database", str(path)]


def _read(folder):
    with closing(sqlite3.connect(folder / "listen.db")) as db:
        assert not db.execute("pragma foreign_key_check").fetchall()
        return db.execute("""SELECT reason,uncertain,group_concat(call,',') FROM
          (SELECT g.*,m.call FROM conversations g JOIN conversation_members m
            ON m.conversation=g.id ORDER BY g.id,m.ordinal)
          GROUP BY id ORDER BY min(call)""").fetchall()


def test_routes_and_rebuild(tmp_path):
    a = {
        "system_id": "test",
        "slot": 1,
        "colour": 0,
        "group": True,
        "destination": "one",
        "source": "left",
    }
    b = dict(a, destination="two")
    reply = dict(a, source="right", frequency_hz=441000000)
    late = {"slot": 1, "colour": 0}
    args = _calls(
        tmp_path,
        (0, a),
        (0, b),
        (2, reply),
        (2, b),
        (3, late),
        (4, dict(a, slot=2)),
        (5, dict(a, colour=1)),
        (7, a),
        (9, dict(a, system_id="other")),
        (10, late),
    )
    for _ in range(2):
        assert cli.main(args) == 0
        assert _read(tmp_path) == [
            ("group", 1, "1,3"),
            ("group", 1, "2,4"),
            ("channel and access", 1, "5"),
            ("group", 1, "6"),
            ("group", 1, "7"),
            ("group", 1, "8"),
            ("group", 1, "9"),
            ("channel and access", 1, "10"),
        ]


def test_network_reference_and_private_radios(tmp_path):
    a = {"system_id": "net", "call_id": 0, "mode": "tetra", "slot": 1}
    b = {"source": "a", "destination": "b", "group": False}
    args = _calls(
        tmp_path,
        (0, a),
        (1, dict(a, frequency_hz=441000000)),
        (2, dict(a, call_id=1)),
        (3, dict(a, slot=2)),
        (4, b),
        (6, dict(b, source="b", destination="a")),
        (8, dict(b, source="c")),
        (9, dict(b, frequency_hz=441000000)),
    )
    assert cli.main(args) == 0
    assert _read(tmp_path) == [
        ("call identifier", 0, "1,2"),
        ("call identifier", 0, "3"),
        ("call identifier", 0, "4"),
        ("private", 1, "5,6"),
        ("private", 1, "7"),
        ("private", 1, "8"),
    ]


@pytest.mark.parametrize("name", [None, "retry.mp3"])
def test_call_update(tmp_path, name):
    with listen_store.run(tmp_path / "calls.db", {}) as (db, run):
        first = {
            "mode": "p25",
            "frequency_hz": 440000000,
            "utc": "2025-01-01T09:00:00Z",
            "event_index": 1,
            "seconds": 2,
            "encrypted": False,
            "file": "first.mp3",
            "status": "audio",
        }
        listen_store.write(db, run, tmp_path, [("calls", first)])
        query = "SELECT encrypted,mp3 FROM calls"
        assert [tuple(row) for row in db.execute(query)] == [(0, str(tmp_path / "first.mp3"))]
        retry = dict(first, encrypted=True, status="encrypted-skip", seconds=1, file=name)
        listen_store.write(db, run, tmp_path, [("calls", retry)])
        assert [tuple(row) for row in db.execute(query)] == [(1, None)]


def test_encrypted_document_not_searchable(tmp_path):
    args = _calls(tmp_path, (0, {"seconds": 2}), (30, {"encrypted": True, "seconds": 2}))
    with closing(sqlite3.connect(tmp_path / "listen.db")) as db, db:
        db.executescript(listen_transcribe._SCHEMA + listen_automatic._SCHEMA)
        db.execute("""INSERT INTO automatic_transcripts
            SELECT id,'fixture','1',run,1,'placeholder','en','[]',1,NULL,1 FROM calls""")
    out = tmp_path / "results"
    assert cli.main([*args, "--words", "placeholder", "--output", str(out)]) == 0
    [row] = [json.loads(line) for line in out.read_text().splitlines()]
    assert row["call"] == 1 and "placeholder" in row["text"]


def test_tone_copy_and_phrase(tmp_path):
    a = {"mode": "nfm", "ctcss_hz": 100, "snr_db": 3, "file": "a.mp3"}
    b = {"mode": "nfm", "dcs_code": "023", "inverted": False}
    args = _calls(
        tmp_path,
        (0, a),
        (
            0,
            dict(
                a,
                receiver="b",
                recording="b",
                utc="2025-01-01T00:00:00.050Z",
                snr_db=15,
                file="b.mp3",
            ),
        ),
        (5, a),
        (6, dict(a, ctcss_hz=110)),
        (7, b),
        (8, dict(b, inverted=True)),
        (9, {"mode": "nfm"}),
        (10, {"mode": "am"}),
    )
    assert cli.main(args) == 0
    assert _read(tmp_path) == [
        ("channel and tone", 1, "1,2,3"),
        ("channel and tone", 1, "4"),
        ("channel and tone", 1, "5"),
        ("channel and tone", 1, "6"),
        ("channel", 1, "7"),
        ("channel", 1, "8"),
    ]
    with closing(sqlite3.connect(tmp_path / "listen.db")) as db:
        db.execute("CREATE VIEW transcript_document AS SELECT 1 AS call,'Example phrase' AS text")
        db.execute("""CREATE VIEW transcript_speakers AS SELECT conversation,call,'voice A' AS label,
            'test' AS method FROM conversation_members WHERE call=3""")
        db.commit()
    out = tmp_path / "results"
    assert cli.main([*args, "--words", "example", "--output", str(out)]) == 0
    rows = [json.loads(line) for line in out.read_text().splitlines()]
    assert [(r["call"], r["copy_of"], r["gap_seconds"]) for r in rows] == [
        (1, 2, 0),
        (2, None, 0),
        (3, None, 3.95),
    ]
    assert rows[2]["speaker"] == "voice A"
    assert rows[2]["utc"] == "2025-01-01T00:00:05.000000Z"
    assert not out.stat().st_mode & 0o077


@pytest.fixture
def silent_clip(tmp_path):
    if not shutil.which("ffmpeg"):
        pytest.skip("ffmpeg is not installed")
    single = tmp_path / "single.mp3"
    subprocess.run(
        [
            "ffmpeg",
            "-loglevel",
            "error",
            "-f",
            "s16le",
            "-ar",
            "16000",
            "-ac",
            "1",
            "-i",
            "pipe:0",
            str(single),
        ],
        input=bytes(32000),
        check=True,
        timeout=10,
    )
    return single


def test_play_imported_clip(tmp_path, silent_clip, monkeypatch):
    monkeypatch.chdir(tmp_path)
    store = tmp_path / "store"
    store.mkdir(mode=0o700)
    source = tmp_path / "clips"
    source.mkdir(mode=0o700)
    clip = silent_clip.rename(source / "single.mp3")
    (source / "calls.csv").write_text(
        "recording,mode,mhz,utc,file,status,seconds\n"
        "generated,am,440,2025-01-01T00:00:01Z,single.mp3,audio,1\n"
    )
    database = ["--database", "store/listen.db"]
    assert cli.main(["listen", "import", *database, "clips"]) == 0
    with closing(sqlite3.connect(store / "listen.db")) as db:
        key = db.execute("SELECT id FROM conversations").fetchone()[0]
        assert db.execute("SELECT mp3 FROM calls").fetchone() == (str(clip),)
    args = ["listen", "conversations", *database]
    out = store / "joined.mp3"
    play = [*args, "--play", key, "--output", str(out)]
    for command in (play, [*play, "--audio-root", "store"], [*args, "--audio-root", "clips"]):
        with pytest.raises(SystemExit) as error:
            cli.main(command)
        assert error.value.code == 2
        assert not out.exists()
    assert cli.main([*play, "--audio-root", "clips"]) == 0
    assert out.stat().st_size > 0


@pytest.mark.parametrize("relative", [False, True])
def test_render_shortens_gap_and_preserves_original(tmp_path, relative, silent_clip):
    single = silent_clip
    data = single.read_bytes()
    a = {"mode": "usb", "file": single.name}
    args = _calls(tmp_path, (0, a), (8, a))
    assert cli.main(args) == 0
    with closing(sqlite3.connect(tmp_path / "listen.db")) as db, db:
        key = db.execute("SELECT id FROM conversations").fetchone()[0]
        if relative:
            db.execute("UPDATE calls SET mp3=?", (single.name,))
    out = tmp_path / "conversation.mp3"
    assert cli.main([*args, "--play", key, "--output", str(out)]) == 0
    pcm = subprocess.run(
        ["ffmpeg", "-loglevel", "error", "-i", str(out), "-f", "s16le", "pipe:1"],
        capture_output=True,
        check=True,
        timeout=10,
    )
    assert 3 <= len(pcm.stdout) / 32000 < 3.2
    assert single.read_bytes() == data

    other = single.with_suffix(".part")
    single.rename(other)
    with closing(sqlite3.connect(tmp_path / "listen.db")) as db, db:
        db.execute("UPDATE calls SET mp3=?", (str(other),))
    incomplete = tmp_path / "incomplete.mp3"
    with pytest.raises(SystemExit) as error:
        cli.main([*args, "--play", key, "--output", str(incomplete)])
    assert error.value.code == 2
    assert not incomplete.exists()


def test_list_without_transcripts_and_replacement(tmp_path):
    args = _calls(
        tmp_path,
        (0, {"source": "left", "destination": "group", "group": True}),
        (2, {"source": "right", "destination": "group", "group": True}),
    )
    assert cli.main(args) == 0
    output = tmp_path / "parts"
    assert cli.main([*args, "--list", "--output", str(output)]) == 0
    rows = [json.loads(line) for line in output.read_text().splitlines()]
    assert [(r["speaker"], r["version"], r["gap_seconds"]) for r in rows] == [
        ("left", 4, 0),
        ("right", 4, 1),
    ]
    assert rows[0]["id"] == rows[1]["id"]
    with listen_store.run(tmp_path / "listen.db", {}) as (db, _), db:
        db.execute("DELETE FROM calls WHERE id=1")
    assert cli.main(args) == 0
    assert _read(tmp_path) == [("group", 1, "2")]


def test_rebuild_preserves_speaker_labels(tmp_path):
    talk = {"source": "left", "destination": "test group", "group": True}
    args = _calls(tmp_path, (0, talk), (2, dict(talk, source="right")), (10, {"mode": "am"}))
    assert cli.main([*args, "--gap", "dmr=2"]) == 0
    path = tmp_path / "listen.db"
    speakers = Speakers()
    with listen_store.run(path, {}, program="transcribe") as (db, run):
        db.executescript(listen_transcribe._SCHEMA)
        with db:
            db.execute(
                """INSERT INTO call_transcripts
                SELECT id,?,'fixture','first','1','second','1','no_speech',NULL,NULL,'[]',1
                FROM calls""",
                (run,),
            )
        assert speakers.update(db, run) == 3

    def saved_labels():
        with closing(sqlite3.connect(path)) as db:
            assert not db.execute("PRAGMA foreign_key_check").fetchall()
            return db.execute("SELECT * FROM transcript_speakers ORDER BY call").fetchall()

    saved = saved_labels()
    assert [row[1:] for row in saved] == [
        (1, "speaker 1", "radio", None, None),
        (2, "speaker 2", "radio", None, None),
        (3, None, "unknown", "off", "no_speech"),
    ]
    assert cli.main(args) == 0
    assert saved_labels() == saved, "rebuild erased cached speaker labels"
    output = tmp_path / "labelled-parts"
    assert cli.main([*args, "--list", "--output", str(output)]) == 0
    assert [json.loads(line)["speaker"] for line in output.read_text().splitlines()] == [
        "speaker 1",
        "speaker 2",
        None,
    ]

    # A number from the old conversation must not follow a turn into a new one.
    assert cli.main([*args, "--gap", "dmr=0.5"]) == 0
    assert saved_labels() == [saved[0], saved[2]]
    with listen_store.run(path, {}, program="transcribe") as (db, run):
        assert speakers.update(db, run) == 1
    assert saved_labels()[1][1:] == (2, "speaker 1", "radio", None, None)


def test_rebuild_drops_labels_for_changed_speaker_evidence(tmp_path):
    path = tmp_path / "listen.db"
    speakers = Speakers()

    def turn(index, source, **fields):
        return "calls", {
            "mode": "dmr",
            "frequency_hz": 440000000,
            "seconds": 1,
            "status": "audio",
            "recording": "a",
            "receiver": "a",
            "utc": f"2025-01-01T00:00:{2 * index:02d}Z",
            "event_index": index,
            "source": source,
            "destination": "test group",
            "group": True,
            **fields,
        }

    def transcribe(db, run):
        with db:
            db.execute(
                """INSERT OR IGNORE INTO call_transcripts
                SELECT id,?,'fixture','first','1','second','1','no_speech',NULL,NULL,'[]',1
                FROM calls""",
                (run,),
            )
        return speakers.update(db, run)

    def saved(db):
        return [tuple(row) for row in db.execute("SELECT * FROM transcript_speakers ORDER BY call")]

    with listen_store.run(path, {}) as (db, run):
        initial = [turn(i, src) for i, src in enumerate(("left", "right", None, None, "left"))]
        listen_store.write(db, run, tmp_path, initial)
        assert cli.main(["listen", "conversations", "--database", str(path), "--gap", "dmr=2"]) == 0
        with listen_store.run(path, {}, program="transcribe") as (speech, job):
            speech.executescript(listen_transcribe._SCHEMA)
            assert transcribe(speech, job) == 5
        old = saved(db)
        assert [row[2:] for row in old] == [
            ("speaker 1", "radio", None, None),
            ("speaker 2", "radio", None, None),
            (None, "unknown", "off", "no_speech"),
            (None, "unknown", "off", "no_speech"),
            ("speaker 1", "radio", None, None),
        ]
        # A second batch in the same writer run can correct source evidence without
        # changing the event key, run or transcript. A better reception can arrive too.
        winner = turn(4, "left", receiver="b", recording="b", snr_db=20)
        listen_store.write(db, run, tmp_path, [turn(1, "left"), turn(2, "left"), winner])
        assert saved(db) == old

    with listen_store.run(path, {}, program="transcribe") as (db, run):
        members = db.execute(
            "SELECT conversation,call,copy_of FROM conversation_members ORDER BY call"
        )
        assert [tuple(row) for row in members] == [
            (old[0][0], i, 6 if i == 5 else None) for i in range(1, 7)
        ]
        assert saved(db) == [old[0], old[3]], "rebuild retained stale speaker evidence"
        assert transcribe(db, run) == 5
        assert [row[1:] for row in saved(db)] == [
            (1, "speaker 1", "radio", None, None),
            (2, "speaker 1", "radio", None, None),
            (3, "speaker 1", "radio", None, None),
            (4, None, "unknown", "off", "no_speech"),
            (6, "speaker 1", "radio", None, None),
        ]
        assert not db.execute("PRAGMA foreign_key_check").fetchall()


def test_missing_audio_keeps_paths_private(tmp_path, capsys):
    import pytest

    args = _calls(tmp_path, (0, {"mode": "am", "file": "missing-recording.mp3"}))
    assert cli.main(args) == 0
    with closing(sqlite3.connect(tmp_path / "listen.db")) as db:
        key = db.execute("SELECT id FROM conversations").fetchone()[0]
    out = tmp_path / "out.mp3"
    with pytest.raises(SystemExit) as error:
        cli.main([*args, "--play", key, "--output", str(out)])
    assert error.value.code == 2
    assert not out.exists()
    assert "missing-recording" not in capsys.readouterr().err


def test_automatic_import_and_harvest_resume(tmp_path):
    path = tmp_path / "listen.db"
    (tmp_path / "calls.csv").write_text(
        "recording,mode,mhz,utc,file,status,seconds\n"
        "generated,am,440,2025-01-01T00:00:01Z,a.mp3,audio,1\n"
        "generated,am,440,2025-01-01T00:00:03Z,b.mp3,audio,1\n"
    )
    for _ in range(2):
        assert cli.main(["listen", "import", "--database", str(path), str(tmp_path)]) == 0
        assert _read(tmp_path) == [("channel", 1, "1,2")]
    import pytest

    with pytest.raises(InterruptedError), listen_store.run(path, {}, program="harvest") as (db, _):
        with db:
            db.execute("DELETE FROM calls WHERE id=1")
        raise InterruptedError
    for _ in range(2):
        with listen_store.run(path, {"backfill": True}, program="harvest"):
            pass
        assert _read(tmp_path) == [("channel", 1, "2")]
        with closing(sqlite3.connect(path)) as db:
            assert (
                db.execute("SELECT id FROM conversations").fetchall()
                == db.execute("SELECT event_key FROM calls").fetchall()
            )


def test_dcs_equivalent_readings_and_measured_gaps(tmp_path):
    a = {
        "mode": "business-fm",
        "dcs_code": "023",
        "inverted": False,
        "alternatives": [{"code": "125", "inverted": True}],
    }
    b = {
        "mode": "business-fm",
        "dcs_code": "125",
        "inverted": True,
        "alternatives": [{"code": "023", "inverted": False}],
    }
    marine = {"mode": "marine-fm"}
    args = _calls(
        tmp_path,
        (0, a),
        (7, b),
        (8, dict(b, alternatives=[])),
        (15, a),
        (20, marine),
        (29, marine),
        (39, marine),
    )
    assert cli.main(args) == 0
    assert _read(tmp_path) == [
        ("channel and tone", 1, "1,2"),
        ("channel and tone", 1, "3"),
        ("channel and tone", 1, "4"),
        ("channel", 1, "5,6"),
        ("channel", 1, "7"),
    ]


def test_measure_all_gaps_then_regroup(tmp_path, capsys):
    args = _calls(tmp_path, (0, {}), (2, {}), (8, {}), (20, {"recording": "other"}))
    assert cli.main(args) == 0
    assert _read(tmp_path) == [("channel", 1, "1,2"), ("channel", 1, "3"), ("channel", 1, "4")]
    capsys.readouterr()
    assert cli.main([*args, "--gaps"]) == 0
    rows = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [(r["through_s"], r["count"]) for r in rows] == [(1, 1), (5, 1)]
    assert cli.main([*args, "--gap", "dmr=5"]) == 0
    with listen_store.run(tmp_path / "listen.db", {}, program="harvest"):
        pass
    assert _read(tmp_path) == [("channel", 1, "1,2,3"), ("channel", 1, "4")]
    with closing(sqlite3.connect(tmp_path / "listen.db")) as db:
        assert db.execute("select sum(total) from conversation_gaps").fetchone() == (2,)


def _members(folder):
    """Each conversation as its calls in order: the number of a call, or (number, copy of)."""
    with closing(sqlite3.connect(folder / "listen.db")) as db:
        found = {}
        for group, call, copy in db.execute(
            """SELECT m.conversation,m.call,m.copy_of FROM conversation_members m
            JOIN conversations g ON g.id=m.conversation ORDER BY g.start_utc,g.id,m.ordinal"""
        ):
            found.setdefault(group, []).append((call, copy) if copy else call)
        return list(found.values())


HZ = 440000000
TALK = {"source": "left", "talkgroup": "group", "group": True, "slot": 1, "seconds": 4}


@pytest.mark.parametrize("legacy", [False, True])
def test_replace_primary_keeps_other_receiver(tmp_path, legacy):
    weak = {"mode": "nfm", "ctcss_hz": 100, "snr_db": 3, "file": "a.mp3", "sample_offset": 0}
    strong = dict(
        weak, recording="b", receiver="b", snr_db=15, file="b.mp3", utc="2025-01-01T00:00:00.050Z"
    )
    args = _calls(tmp_path, (0, weak), (0, strong))
    assert _members(tmp_path) == [[(1, 2), 2]]
    path = tmp_path / "listen.db"
    with closing(sqlite3.connect(path)) as db, db:
        if legacy:
            # Recreate the old on-disk layout before opening the replacement writer.
            db.executescript("""
                ALTER TABLE conversation_members RENAME TO old_members;
                CREATE TABLE conversation_members(
                    conversation TEXT REFERENCES conversations ON DELETE CASCADE,
                    ordinal INTEGER NOT NULL, call BIGINT PRIMARY KEY REFERENCES calls(id) ON DELETE CASCADE,
                    copy_of BIGINT REFERENCES calls(id) ON DELETE CASCADE, speaker TEXT, gap_seconds DOUBLE PRECISION,
                    UNIQUE(conversation,ordinal));
                INSERT INTO conversation_members SELECT * FROM old_members;
                DROP TABLE old_members;
                CREATE INDEX conversation_member_copy ON conversation_members(copy_of);
            """)
        db.execute("""CREATE TABLE transcript_speakers(
            conversation TEXT NOT NULL, call INTEGER PRIMARY KEY REFERENCES conversation_members(call) ON DELETE CASCADE,
            label TEXT, method TEXT NOT NULL)""")
        db.execute("""INSERT INTO transcript_speakers
            SELECT conversation,call,'speaker ' || call,'radio' FROM conversation_members""")
        key = db.execute("SELECT conversation FROM conversation_members WHERE call=1").fetchone()[0]

    def check_survivor(db):
        assert not db.execute("PRAGMA foreign_key_check").fetchall()
        assert [tuple(r) for r in db.execute("SELECT call,copy_of FROM conversation_members")] == [
            (1, None)
        ]
        assert [tuple(r) for r in db.execute("SELECT * FROM transcript_speakers")] == [
            (key, 1, "speaker 1", "radio")
        ]

    with listen_store.run(path, {}) as (db, run):
        listen_store.replace(
            db,
            run,
            tmp_path,
            [],
            {"path": str(tmp_path / "b")},
            frequency_hz=HZ,
            decoder="nfm",
            generation=1,
        )
        assert [r[0] for r in db.execute("SELECT id FROM calls")] == [1]
        check_survivor(db)  # Before the end-of-run regroup could hide a cascade.
    assert cli.main(args) == 0
    with closing(sqlite3.connect(path)) as db:
        check_survivor(db)


def test_one_transmission_at_several_tunings(tmp_path):
    """The best one is the call. The next speaker joins, also at another of the tunings."""
    args = _calls(
        tmp_path,
        (0, dict(TALK, frequency_hz=HZ - 100, snr_db=30)),  # clear, but its sound was not kept
        (0, dict(TALK, frequency_hz=HZ, snr_db=9, file="a.mp3")),
        (0, dict(TALK, frequency_hz=HZ + 800, snr_db=12, file="b.mp3")),
        (0, dict(TALK, frequency_hz=HZ + 900, snr_db=20, seconds=2, file="c.mp3")),  # only a part
        (6, dict(TALK, frequency_hz=HZ - 1200, source="right", file="d.mp3")),
        (6, dict(TALK, frequency_hz=HZ + 300, source=None, snr_db=20, file="e.mp3")),
    )
    assert cli.main(args) == 0
    [group] = _members(tmp_path)
    assert sorted(map(str, group)) == sorted(map(str, [(1, 3), (2, 3), 3, (4, 3), 5, (6, 5)]))
    out = tmp_path / "parts"
    assert cli.main([*args, "--list", "--output", str(out)]) == 0
    rows = [json.loads(line) for line in out.read_text().splitlines()]
    # The pause belongs to the transmission, whichever of its readings is listed first.
    assert {(r["speaker"] or "right", r["gap_seconds"]) for r in rows} == {
        ("left", 0),
        ("right", 2),
    }


def test_a_reading_that_was_cut_loses_nothing(tmp_path):
    part = {"mode": "nfm", "frequency_hz": HZ, "file": "a.mp3", "snr_db": 30}
    whole = {"mode": "nfm", "frequency_hz": HZ + 500, "seconds": 10, "snr_db": 10}
    args = _calls(
        tmp_path,
        (0, dict(whole, file="b.mp3")),
        (0, dict(part, seconds=4)),
        (6, dict(part, seconds=4)),
        # The same without the sound of the long one: both parts are heard.
        (30, dict(whole, seconds=10)),
        (30, dict(part, seconds=4)),
        (36, dict(part, seconds=4)),
    )
    assert cli.main(args) == 0
    first, second = _members(tmp_path)
    assert sorted(map(str, first)) == sorted(map(str, [1, (2, 1), (3, 1)]))
    assert [one for one in second if isinstance(one, int)] == [5, 6]
    assert [one[0] for one in second if not isinstance(one, int)] == [4]


@pytest.mark.parametrize(
    "other",
    [
        {"frequency_hz": HZ + 3125},
        {"slot": 2},
        {"mode": "nxdn96"},
        {"recording": "b", "receiver": "a"},
        {"source": "right"},
        {"talkgroup": "another"},
        {"call_id": "2", "system_id": "net"},
        {"call_id": "1", "system_id": "another"},
        {"talkgroup": None, "destination": "group", "group": False},
        {"encrypted": True, "status": "encrypted-skip"},
        {"utc": "2025-01-01T00:00:02.500Z"},  # less than half of the time is shared
    ],
)
def test_what_is_not_the_same_transmission(tmp_path, other):
    first = dict(TALK, frequency_hz=HZ, call_id="1", system_id="net")
    args = _calls(tmp_path, (0, first), (0, first | {"frequency_hz": HZ + 100} | other))
    assert cli.main(args) == 0
    assert all(isinstance(one, int) for group in _members(tmp_path) for one in group)


def test_small_steps_do_not_reach_the_next_channel(tmp_path):
    """Readings all the way between two channels. Each belongs to one, and the two stay apart."""
    steps = range(0, 6251, 1250)
    args = _calls(
        tmp_path,
        *((0, {"mode": "nfm", "frequency_hz": HZ + n, "seconds": 4,
               "snr_db": 30 if n in (0, 6250) else 5}) for n in steps),
        (6, {"mode": "nfm", "frequency_hz": HZ, "seconds": 4}),
        (6, {"mode": "nfm", "frequency_hz": HZ + 6250, "seconds": 4}),
    )  # fmt: skip
    assert cli.main(args) == 0
    groups = [[one for one in group if isinstance(one, int)] for group in _members(tmp_path)]
    assert sorted(groups) == [[1, 7], [6, 8]]
    assert sum(len(group) for group in _members(tmp_path)) == 8


def test_a_new_conversation_has_its_own_channel(tmp_path):
    """What was heard long before on a tuning near by does not decide who belongs together."""
    assert _heard(tmp_path, (0, 0), (30, 3000), (36, 5000)) == [[1], [2, 3]]


def _heard(folder, *calls):
    talks = ((n, {"mode": "nfm", "frequency_hz": HZ + hz, "seconds": 4}) for n, hz in calls)
    assert cli.main(_calls(folder, *talks)) == 0
    return _members(folder)


def test_a_call_between_two_channels(tmp_path):
    """When the nearest conversation is over, the other one near by may be over too, or not."""
    for name, second, groups in ("over", 1, [[1], [2], [3]]), ("open", 24, [[1], [2, 3]]):
        folder = tmp_path / name
        folder.mkdir(0o700)
        assert _heard(folder, (0, 0), (second, 4000), (30, 1900)) == groups


@pytest.mark.parametrize("document", ["automatic_document", "transcript_document"])
def test_short_transcripts_do_not_match_but_the_call_stays(tmp_path, document):
    args = _calls(
        tmp_path,
        (0, {"mode": "nfm", "seconds": 0.02}),
        (1, {"mode": "nfm", "seconds": 0.060}),
        (2, {"mode": "nfm", "seconds": 0.061}),
    )
    assert cli.main(args) == 0
    with closing(sqlite3.connect(tmp_path / "listen.db")) as db:
        db.execute(f"""CREATE VIEW {document} AS SELECT 1 AS call,'fleeting' AS text
            UNION ALL SELECT 2,'fleeting' UNION ALL SELECT 3,'longer'""")

    def search(word):
        out = tmp_path / word
        assert cli.main([*args, "--words", word, "--output", str(out)]) == 0
        return [json.loads(line) for line in out.read_text().splitlines()]

    assert search("fleeting") == []
    assert [r["text"] for r in search("longer")] == [
        "too short to trust",
        "too short to trust",
        "longer",
    ]
    with closing(sqlite3.connect(tmp_path / "listen.db")) as db:
        assert db.execute(f"SELECT count(*) FROM {document} WHERE text='fleeting'").fetchone() == (
            2,
        )
