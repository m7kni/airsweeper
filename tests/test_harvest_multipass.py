"""Busy invented recordings still make one plan entry and one complete harvest."""

import json
import sqlite3
from contextlib import closing

import numpy as np

from airsweeper import cli
from airsweeper.harvest import stream
from airsweeper.synth.scene import mix, write_scene

CENTRE = 200_000_000


def test_channel_too_wide_is_named(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(stream, "PASS_RATE", 100_000)
    iq = mix([], CENTRE, 200_000, 0.5, np.random.default_rng(4))
    write_scene(tmp_path, "wide", iq, CENTRE, 200_000)
    channel = ["--channel", f"{CENTRE}:90000:observe"]
    assert cli.main(["cluster-plan", str(tmp_path), *channel]) != 0
    assert f"{CENTRE}:90000 needs 200000 S/s" in capsys.readouterr().err
    args = ["harvest", "--data", str(tmp_path / "out"), "--retain", str(tmp_path)]
    assert cli.main([*args, *channel]) != 0
    assert f"{CENTRE}:90000 needs 200000 S/s" in capsys.readouterr().err


def test_busy_recording_completes(tmp_path, capsys):
    # 33 different tunings at 2 MS/s each, just over the old 64 MS/s ceiling.
    iq = mix([], CENTRE, 2_000_000, 0.4, np.random.default_rng(4))
    write_scene(tmp_path, "busy", iq, CENTRE, 2_000_000)
    centres = [CENTRE + i * 10000 for i in range(-16, 17)]
    channels = [arg for hz in centres for arg in ("--channel", f"{hz}:1010000:observe")]
    code = cli.main(["cluster-plan", str(tmp_path), "--reader", "observe", *channels])
    preview = capsys.readouterr()
    assert code == 0, preview.err
    entry = json.loads(preview.out)
    assert entry["passes"] == 5
    assert entry["cost"] > 33 * entry["seconds"]
    result = tmp_path / "result"
    args = ["harvest", "--data", str(result), "--retain", entry["metadata"], *channels]
    assert cli.main(args) == 0
    with closing(sqlite3.connect(result / "harvest.db")) as db:
        assert db.execute("select hz,visits from harvest order by hz").fetchall() == [
            (hz, 1) for hz in centres
        ]
