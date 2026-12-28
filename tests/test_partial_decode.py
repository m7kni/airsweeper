"""Untrusted clear fields must remain attached to their original check outcome."""

import json
import sqlite3
from contextlib import closing

import numpy as np
import pytest

from airsweeper import cli, listen_search, listen_sensors, listen_store
from airsweeper.harvest import decode, parse
from airsweeper.model import Certainty
from airsweeper.synth import scene


def report():
    return {
        "mode": "pocsag",
        "frequency_hz": 100000,
        "sample_offset": 10,
        "utc": "2025-01-01T00:00:00Z",
        "passed": False,
        "partial_decode": {"reason": "check_failed", "corrected": 2, "fields": ["digits"]},
        "decoded": {"address": 12, "digits": [1, None, 3], "text": "A?C"},
    }


@pytest.mark.parametrize("first", [True, False])
@pytest.mark.parametrize("passed", [False, None])
def test_partial_raw(tmp_path, first, passed):
    row = report()
    row["passed"] = passed
    row["partial_decode"] = {"reason": "check_failed" if passed is False else "truncated"}
    row["decoded"] = {"frame_hex": "00aB"}
    checked = {k: v for k, v in row.items() if k != "partial_decode"}
    checked.update(passed=True, check="test")
    items = [("messages", item) for item in ((row, checked) if first else (checked, row))]
    with listen_store.run(tmp_path / "private.db", {}) as (db, run):
        for _ in range(2):
            listen_store.write(db, run, tmp_path, items)
        rows = db.execute("SELECT passed,raw,fields FROM messages ORDER BY passed DESC").fetchall()
        assert [(ok, data) for ok, data, _ in rows] == [(1, b"\0\xab"), (passed, b"\0\xab")]
        assert "partial_decode" not in json.loads(rows[0][2])
        assert json.loads(rows[1][2])["partial_decode"] == row["partial_decode"]
        db.execute("UPDATE messages SET raw=x'00cc' WHERE passed IS NOT 1")
        with pytest.raises(ValueError, match="partial"):
            list(listen_search._rows(db, "messages"))


def test_partial_round_trip(tmp_path):
    path = tmp_path / "private.db"
    row = report()
    missing = dict(row, sample_offset=11, passed=None, partial_decode={"reason": "repeat_only"})
    checked = {k: v for k, v in row.items() if k != "partial_decode"}
    checked.update(passed=True, check="test", decoded={"text": "ABC"})
    reports = tmp_path / "messages.jsonl"
    reports.write_text("".join(json.dumps(item) + "\n" for item in (row, missing, checked)))
    for _ in range(2):
        assert (
            cli.main(["listen", "import", "--database", str(path), "--save-data", str(tmp_path)])
            == 0
        )
    with closing(sqlite3.connect(path)) as db:
        stored = db.execute("SELECT passed,text FROM messages ORDER BY id").fetchall()
        assert stored == [(0, None), (None, None), (1, "ABC")], "partial was indexed or upgraded"
    out = tmp_path / "report"
    assert cli.main(["listen", "query", "--database", str(path), "--output", str(out)]) == 0
    rows = [json.loads(line) for line in out.read_text().splitlines()]
    for want in (row, missing):
        [got] = [v for v in rows if v.get("partial_decode") == want["partial_decode"]]
        assert got["passed"] is want["passed"] and got["decoded"] == want["decoded"]
        assert got["certainty"] == "measured" and "parties" not in got


@pytest.mark.parametrize(
    "change",
    [
        {"passed": True},
        {"passed": 0},
        {"passed": None},
        {"check": "CRC"},
        {"partial_decode": None},
        {"partial_decode": {"reason": "other"}},
        {"partial_decode": {"reason": "check_failed", "corrected": -1}},
        {"partial_decode": {"reason": "check_failed", "corrected": True}},
        {"partial_decode": {"reason": "check_failed", "fields": "digits"}},
        {"partial_decode": {"reason": "check_failed", "fields": [""]}},
        {"partial_decode": {"reason": "check_failed", "extra": 0}},
        {"certainty": "decoded"},
        {"decoded": {"digits": [1], "certainty": "decoded"}},
        {"decoded": {"digits": [1], "encrypted": True, "text": "ABC"}},
        {"decoded": {"digits": [1], "protected": True}},
        {"decoded": {"digits": [1], "detail": [{"protected": True}]}},
        {"decoded": {"digits": [1], "passed": True}},
        {"decoded": {"digits": [1], "frame_hex": "abc"}},
        {"decoded": {"digits": [1], "frame_hex": "qq"}},
        {"decoded": {"digits": [1], "frame_hex": "abcd", "protected": True}},
        {"decoded": {"digits": [1], "other": {"frame_hex": "abcd"}}},
        {"parties": [{"role": "device", "value": "invented", "scheme": "test"}]},
        {"latitude": 0, "longitude": 0},
    ],
)
def test_invalid_partial(tmp_path, change):
    with listen_store.run(tmp_path / "private.db", {}) as (db, run):
        with pytest.raises(ValueError, match="partial"):
            listen_store.write(db, run, tmp_path, [("messages", report() | change)])
        assert db.execute("SELECT count(*) FROM messages").fetchone()[0] == 0


@pytest.mark.parametrize(
    "column,value", [("passed", 1), ("passed", None), ("text", "ABC"), ("encrypted", 1)]
)
def test_replica_rechecks_partial_columns(tmp_path, column, value):
    with listen_store.run(tmp_path / "private.db", {}) as (db, run):
        listen_store.write(db, run, tmp_path, [("messages", report())])
        with db:
            db.execute(f"UPDATE messages SET {column}=?", (value,))
        with pytest.raises(ValueError, match="partial"):
            list(listen_search._rows(db, "messages"))


@pytest.mark.parametrize("kind", ["positions", "calls", "observations"])
def test_partial_only_in_messages(tmp_path, kind):
    with (
        listen_store.run(tmp_path / "private.db", {}) as (db, run),
        pytest.raises(ValueError, match="partial"),
    ):
        listen_store.write(db, run, tmp_path, [(kind, report())])


def test_partial_replace_and_legacy(tmp_path):
    row = report()
    new = dict(
        row,
        passed=None,
        partial_decode={"reason": "truncated"},
        certainty="likely",
        decoded={"text": None, "digits": [1, None]},
    )
    legacy = {k: v for k, v in row.items() if k != "partial_decode"}
    with listen_store.run(tmp_path / "private.db", {}) as (db, run):
        for item in (row, legacy, new):
            listen_store.write(db, run, tmp_path, [("messages", item)])
        partial, old = db.execute("SELECT passed,fields FROM messages ORDER BY id").fetchall()
        assert partial[0] is None and json.loads(partial[1]) == new
        assert old[0] == 0 and "partial_decode" not in json.loads(old[1])
        with pytest.raises(ValueError, match="partial"):
            listen_store.write(
                db, run, tmp_path, [("messages", {k: v for k, v in new.items() if k != "passed"})]
            )


def test_partial_harvest(tmp_path, monkeypatch):
    centre, rate = 200_000_000, 480_000
    iq = scene.mix([], centre, rate, 1, np.random.default_rng(73))
    meta = scene.write_scene(tmp_path, "example", iq, centre, rate)
    requests = parse([f"{centre}:120000:packet-eurochron"])

    def read(*args):
        yield (
            0.1,
            None,
            {
                "partial_decode": {"reason": "repeat_only"},
                "passed": None,
                "decoded": {"temperature": 12, "frame_hex": "00ab"},
            },
        )

    monkeypatch.setattr(listen_sensors, "read", read)
    for retain in (True, False):
        work = decode.Work(
            tmp_path / "example.sigmf-meta", meta, requests, 0, False, tmp_path, retain
        )
        rows, errors, _, _ = decode.scan(work, None)
        assert not errors
        result = rows[requests[0], 0]
        assert result.checked_words == 0 and result.certainty <= Certainty.MEASURED
        if retain:
            [row] = [v for kind, v in result.output if kind == "messages"]
            assert row["partial_decode"] == {"reason": "repeat_only"}
            assert row["passed"] is None
            assert row["decoded"] == {"temperature": 12, "frame_hex": "00ab"}
        else:
            assert not result.output
