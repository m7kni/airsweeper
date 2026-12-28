"""Invented single-block MDC1200 and FleetSync calling bursts over narrow FM."""

import json
import sqlite3
from contextlib import closing

import numpy as np
import pytest

from airsweeper import cli
from airsweeper.synth import calling
from airsweeper.synth.scene import write_scene


@pytest.mark.parametrize(
    "mode,make,unit", [("mdc1200", calling.mdc, 21), ("fleetsync", calling.fleet, 1020)]
)
def test_checked_calling_burst(tmp_path, mode, make, unit):
    iq = np.concatenate(
        [np.pad(calling.burst(make(unit, damage)), 9600) for damage in (False, True)]
    )
    write_scene(tmp_path / "recordings", "demo", iq, 440000000, 48000)
    path = tmp_path / "out" / "listen.db"
    args = [
        "listen",
        "440",
        "--mode",
        "nfm",
        "--data",
        str(tmp_path),
        "--out",
        str(path.parent),
        "--database",
        str(path),
        "--save-data",
    ]
    assert cli.main(args) == 0
    with closing(sqlite3.connect(path)) as db:
        rows = db.execute("SELECT protocol,passed,fields FROM messages").fetchall()
    assert [(protocol, passed) for protocol, passed, _ in rows] == [(mode, 1)]
    row = json.loads(rows[0][2])
    assert 9600 < row["sample_offset"] < 14000
    fields = row["decoded"]
    if mode == "mdc1200":
        assert (fields["opcode"], fields["argument"], fields["unit"]) == (1, 128, 21)
    else:
        assert (fields["fleet"], fields["source"], fields["destination"]) == (102, 1020, 1022)
