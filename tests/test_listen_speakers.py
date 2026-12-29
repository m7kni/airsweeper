"""Exercise conversation labels with invented embedding vectors, without audio."""

import json
import sqlite3
from contextlib import closing

import numpy as np
import pytest

from airsweeper import cli, listen_automatic, listen_store, listen_transcribe
from airsweeper.listen_speakers import Speakers
from airsweeper.synth.base import random_bits


def test_speaker_inspection_without_media(tmp_path, capsys):
    path = tmp_path / "calls.db"
    settings = tmp_path / "settings.toml"
    settings.write_text("[speakers]\nenabled=false\n")
    with listen_store.run(path, {}) as (db, run):
        row = {
            "mode": "nfm",
            "mhz": 440,
            "utc": "2025-01-01T00:00:00Z",
            "status": "audio",
            "seconds": 4,
        }
        listen_store.write(db, run, tmp_path, [("calls", row)])
        db.executescript(
            listen_transcribe._SCHEMA
            + """
            INSERT INTO call_transcripts VALUES(1,1,'reader','a','1','b','1','uncertain',NULL,NULL,'[]',1);
        """
        )
    args = [
        "listen",
        "transcribe",
        "--config",
        str(settings),
        "--database",
        str(path),
        "--speaker-turns",
        "1",
    ]
    assert cli.main(args) == 0
    assert json.loads(capsys.readouterr().out) == [
        {"label": None, "start": None, "end": None, "reason": "disabled"}
    ]
    with closing(sqlite3.connect(path)) as db:
        assert not db.execute(
            "SELECT 1 FROM sqlite_schema WHERE name='transcript_speakers'"
        ).fetchone()


@pytest.mark.parametrize("change", ["insert", "update", "first_run"])
def test_automatic_refresh_replaces_no_speech(change):
    speakers = Speakers("local")
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript("""
            CREATE TABLE calls(id INTEGER PRIMARY KEY,protocol,source,mp3,encrypted);
            CREATE TABLE conversation_members(conversation,ordinal,call INTEGER PRIMARY KEY,copy_of);
            CREATE TABLE call_transcripts(call,status);
            INSERT INTO calls VALUES(1,'nfm',NULL,NULL,0);
            INSERT INTO conversation_members VALUES('group',1,1,NULL);
            INSERT INTO call_transcripts VALUES(1,'no_speech');
        """)
        if change != "first_run":
            db.executescript(listen_automatic._SCHEMA)
        insert = (
            "INSERT INTO automatic_transcripts VALUES(1,'model','v1',1,1,NULL,NULL,'[]',NULL,?,1)"
        )
        if change == "update":
            db.execute(insert, ("failed",))
        assert speakers.update(db) == 1
        reason = "SELECT reason FROM transcript_speakers WHERE call=1"
        assert db.execute(reason).fetchone() == ("no_speech",)
        if change == "first_run":
            db.executescript(listen_automatic._SCHEMA)
        if change == "update":
            db.execute("UPDATE automatic_transcripts SET failure=NULL")
        else:
            db.execute(insert, (None,))
        speakers.update(db)
        assert db.execute(reason).fetchone() == ("missing_audio",)
        assert speakers.update(db) == 0
        db.execute("UPDATE automatic_transcripts SET failure='failed'")
        assert speakers.update(db) == 1
        assert db.execute(reason).fetchone() == ("no_speech",)


@pytest.mark.parametrize("change", [False, True])
def test_timed_turns_inside_one_speech_region(monkeypatch, change):
    """Exercise the split and clustering together, using sample indices instead of audio."""
    speakers = Speakers("local", ten_vad="local")
    start = 3200
    middle = start + 3 * 16000
    stop = middle + 3 * 16000
    axis = random_bits(np.random.default_rng(7), 256).astype(float)
    other = 1 - axis if change else axis

    def embedding(indices):
        # A window crossing the boundary contains a mixture of the two vectors.
        return (indices < middle).sum() * axis + (indices >= middle).sum() * other

    monkeypatch.setattr(listen_transcribe, "_pcm", lambda data, rate: np.arange(stop + start))
    monkeypatch.setattr(speakers, "_regions", lambda indices: [(start, stop)])
    monkeypatch.setattr(speakers, "_embed", embedding)
    spans = speakers.measure(b"")
    turns = speakers.segments([(1, "nfm", None, None, "automatic")], {}, measured={1: spans})
    expected = (
        [("speaker 1", start, middle), ("speaker 2", middle, stop)]
        if change
        else [("speaker 1", start, stop)]
    )
    assert [(turn.label, turn.start, turn.end) for turn in turns] == expected


def test_repeat_in_similarity_gap_gets_a_distinct_label(monkeypatch):
    speakers = Speakers("model", threshold=0.55)
    vectors = {"a": np.array([1.0, 0.0]), "b": np.array([0.4, np.sqrt(0.84)])}
    monkeypatch.setattr(speakers, "_voice", vectors.__getitem__)
    rows = [(i, "nfm", None, path, "automatic") for i, path in enumerate("abba")]
    assert [label for _, label, *_ in speakers.labels(rows, {})] == [
        "speaker 1",
        "speaker 2",
        "speaker 2",
        "speaker 1",
    ]


@pytest.mark.parametrize(
    ("angles", "expected"),
    [
        # The closest pair (50, 80) must merge before the earlier pair (0, 50).
        ([0, 50, 80], [1, 2, 2]),
        # The normalised centre at 15 degrees reaches 70, the first turn alone cannot.
        ([0, 30, 70], [1, 1, 1]),
        # Two turns at zero pull the centre back to about ten degrees.
        ([0, 0, 28, 69], [1, 1, 1, 2]),
    ],
)
def test_closest_unit_centroids_weight_each_turn(monkeypatch, angles, expected):
    speakers = Speakers("model", threshold=0.565)
    radians = np.deg2rad(angles)
    vectors = np.column_stack((np.cos(radians), np.sin(radians)))
    monkeypatch.setattr(speakers, "_voice", lambda path: vectors[int(path)])
    rows = [(i, "nfm", None, str(i), "automatic") for i in range(len(angles))]
    assert [label for _, label, *_ in speakers.labels(rows, {})] == [
        f"speaker {n}" for n in expected
    ]


def test_ambiguous_turn_does_not_claim_a_radio_number(monkeypatch):
    speakers = Speakers("model", threshold=0.55)
    vectors = {"a": np.array([1, 0]), "b": np.array([0, 1]), "both": np.array([1, 1])}
    monkeypatch.setattr(speakers, "_voice", vectors.__getitem__)
    rows = [
        (1, "nfm", None, "both", "automatic"),
        (2, "nfm", None, "a", "automatic"),
        (3, "dmr", "new", None, "automatic"),
        (4, "nfm", None, "b", "automatic"),
        (5, "dmr", "old", None, "automatic"),
    ]
    assert [(label, reason) for _, label, _, _, reason in speakers.labels(rows, {"old": 2})] == [
        (None, "ambiguous"),
        ("speaker 1", None),
        ("speaker 3", None),
        ("speaker 4", None),
        ("speaker 2", None),
    ]
