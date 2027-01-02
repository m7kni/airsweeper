"""Private RDS exports and metadata-only harvest on an invented service without audio."""

import json
import sqlite3
from contextlib import closing

import numpy as np
import pytest

from airsweeper import cli
from airsweeper.synth.broadcast import STATION
from airsweeper.synth.scene import write_scene
from tests.detectors.test_broadcast import CENTRE, _service_signal


def _source(folder, monkeypatch, quiet=False):
    iq, rate = _service_signal(monkeypatch)
    if quiet:
        iq = np.ones_like(iq)
    write_scene(folder, "service", iq, CENTRE, rate)
    return str(folder / "service.sigmf-meta")


def export(folder, source):
    return [
        "listen",
        "100",
        "--mode",
        "rds",
        "--data",
        str(folder),
        "--in",
        source,
        "--out",
        str(folder / "out"),
        "--database",
        str(folder / "listen.db"),
        "--save-data",
    ]


def harvest(folder, source, *extra):
    args = ["harvest", "--data", str(folder), "--retain"]
    for mode in ("broadcast-fm", *extra):
        args.extend(["--channel", f"{CENTRE}:180000:{mode}"])
    assert cli.main([*args, source]) == 0
    return folder / "harvest.db"


def _checked(fields):
    assert fields["pi"] == "FACE" and fields["pty"] == 10
    assert fields["af_khz"] == [87600] and fields["blocks"] >= 5


def _private(db):
    assert db.execute("SELECT count(*) FROM calls").fetchone() == (0,)
    dump = "".join(db.iterdump())
    assert "radiotext" not in dump.lower()


def test_rds_command_private_then_opt_in(tmp_path, monkeypatch, capsys):
    assert cli.main(["listen", "modes"]) == 0
    assert "rds" in capsys.readouterr().out.split()
    args = export(tmp_path, _source(tmp_path, monkeypatch))
    assert cli.main(args[:-1]) != 0
    assert cli.main(args) == 0
    with closing(sqlite3.connect(tmp_path / "listen.db")) as db:
        (row,) = db.execute("SELECT fields,text,raw FROM messages WHERE passed=1").fetchall()
        data = json.loads(row[0])["decoded"]
        _checked(data)
        # #1643 AC2: checked clear RDS frames retain frame_hex in raw; text still needs opt-in.
        assert row[1] is None and row[2] == bytes.fromhex(data["frame_hex"])
        _private(db)
    # Same recording and output: the metadata checkpoint must not hide the opt-in.
    (tmp_path / "config.toml").write_text('[content]\nstore_for=["rds"]\n')
    assert cli.main(args) == 0
    with closing(sqlite3.connect(tmp_path / "listen.db")) as db:
        assert db.execute("SELECT text FROM messages").fetchall() == [
            ("TEST1 RADIOTEXT ON AIRSWEEPER",)
        ]
    assert not list(tmp_path.rglob("*.mp3"))
    assert "RADIOTEXT" not in str(capsys.readouterr())


@pytest.mark.parametrize("extra", [(), ("metadata-rds", "observe")])
def test_rds_harvest_checked_metadata(tmp_path, monkeypatch, extra):
    (tmp_path / "config.toml").write_text('[content]\nstore_for=["wfm"]\n')
    path = harvest(tmp_path, _source(tmp_path, monkeypatch), *extra)
    with closing(sqlite3.connect(path)) as db:
        (row,) = db.execute(
            "SELECT fields FROM observations WHERE protocol='rds' AND json_extract(fields,'$.passed')=1"
        ).fetchall()
        fields = json.loads(row[0])
        _checked(fields)
        assert fields["metadata_only"] and fields["check"]
        assert db.execute("SELECT count(*) FROM messages").fetchone() == (0,)
        # A metadata-only broadcast keeps no cut of its own; an independently
        # requested observer keeps its own interval.
        assert db.execute("SELECT count(*) FROM intervals").fetchone() == (
            (1,) if "observe" in extra else (0,)
        )
        if "metadata-rds" in extra:
            assert fields["decoder"] == "metadata-rds"
            assert fields["station"] == STATION
            assert fields["radiotext"] == "TEST1 RADIOTEXT ON AIRSWEEPER"
            assert db.execute("SELECT count(*) FROM calls").fetchone() == (0,)
        else:
            assert fields["station"] == STATION
            assert "radiotext" not in fields
            _private(db)
    assert not list(tmp_path.rglob("*.mp3"))


def test_rds_quiet(tmp_path, monkeypatch):
    source = _source(tmp_path, monkeypatch, quiet=True)
    assert cli.main(export(tmp_path, source)) == 0
    for path in (tmp_path / "listen.db", harvest(tmp_path, source)):
        with closing(sqlite3.connect(path)) as db:
            assert db.execute("SELECT count(*) FROM messages").fetchone() == (0,)
            assert db.execute(
                "SELECT count(*) FROM observations WHERE protocol='rds'"
            ).fetchone() == (0,)
            _private(db)
