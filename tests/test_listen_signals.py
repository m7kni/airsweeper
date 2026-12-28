"""Metadata and weather pictures through the offline command, on invented channels."""

import json
import sqlite3
from contextlib import closing

import numpy as np
import pytest
from PIL import Image
from scipy.signal import resample_poly

from airsweeper import cli, listen_space
from airsweeper.synth import aviation, ofdm, satellite
from airsweeper.synth.scene import write_scene


def _listen(tmp_path, mode, iq, rate):
    write_scene(tmp_path / "recordings", "example", iq, 600000000, rate)
    folder = tmp_path / "private"
    path = folder / "listen.db"
    assert (
        cli.main(
            [
                "listen",
                "600",
                "--mode",
                mode,
                "--data",
                str(tmp_path),
                "--out",
                str(folder),
                "--database",
                str(path),
                "--save-data",
            ]
        )
        == 0
    )
    return path


@pytest.mark.parametrize("mode", ["dme", "nav-ident", "dvbt-tps"])
def test_signal_cli(tmp_path, mode, capsys):
    assert cli.main(["listen", "modes"]) == 0
    assert mode in capsys.readouterr().out.split(), "missing signalling mode"
    rng = np.random.default_rng(5)
    if mode == "dme":
        rate = aviation.DME_RATE
        noise = rng.normal(size=rate).astype("f4").view("c8")
        iq = aviation.dme(rng, 0.5) + noise * 0.02
    elif mode == "nav-ident":
        rate = aviation.NAV_RATE
        iq = aviation.vor(rng, 20)
    else:
        rate = 10000000
        iq = resample_poly(ofdm.dvb_t(rng, 0.26, 32, True), 35, 32)
    path = _listen(tmp_path, mode, iq, rate)
    with closing(sqlite3.connect(path)) as db:
        rows = db.execute("SELECT fields FROM observations WHERE protocol=?", (mode,)).fetchall()
        assert not db.execute("SELECT 1 FROM messages").fetchall()
    assert rows
    data = json.loads(rows[0][0])["decoded"]
    if mode == "dme":
        assert data["type"] == "pulse pairs"
    elif mode == "nav-ident":
        assert data["text"] == "TST"
    else:
        assert data["code_rate"] == "2/3" and data["blocks"] > 0


@pytest.mark.parametrize(("mode", "rate"), [("lrpt", 1000000), ("hrpt", 6000000)])
def test_picture_output(tmp_path, monkeypatch, mode, rate):
    def external(args, work):
        data = np.random.default_rng(11).integers(0, 256, (12, 223))
        words = np.concatenate([data, satellite.reed_solomon(data)], axis=1).astype("u1")
        frames = b"".join(
            bytes.fromhex("1acffc1d") + frame.T.tobytes() for frame in words.reshape(3, 4, 255)
        )
        (work / "test.cadu").write_bytes(frames)
        Image.new("RGB", (3, 4)).save(work / "test.png")

    monkeypatch.setattr(listen_space, "_run", external)
    monkeypatch.delenv("SATDUMP_PICTURES", raising=False)
    monkeypatch.delenv("SATDUMP_WEATHER", raising=False)
    iq = np.zeros(rate // 5, "c8")
    path = _listen(tmp_path, mode, iq, rate)
    with closing(sqlite3.connect(path)) as db:
        (fields,) = db.execute("SELECT fields FROM messages WHERE passed=1").fetchone()
    image = path.parent / json.loads(fields)["decoded"]["image"]
    with Image.open(image) as png:
        assert png.size == (3, 4)
    assert image.stat().st_mode & 0o077 == 0
