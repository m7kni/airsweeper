"""Invented aviation recordings through the listen command and private database."""

import json
import sqlite3
from contextlib import closing

import numpy as np
import pytest

from airsweeper import cli
from airsweeper.synth.scene import write_scene


def _recording(mode):
    from airsweeper.synth import acars, listen_modes, uat, vdlreader

    if mode == "acars":
        return np.concatenate([acars.burst(acars.position()), acars.burst(None, bid="A")]), 48000
    if mode == "vdl2":
        addresses = bytes.fromhex("aaaaaaab cccccccd")
        xid = addresses + bytes.fromhex("bf 82 80 0004 03 02 0000")
        return vdlreader.burst(xid), vdlreader.RATE
    if mode == "uat":
        return np.concatenate([uat.aircraft(), uat.ground()]), uat.RATE
    if mode == "mode-s":
        return np.concatenate(
            [listen_modes.replies(repeat=True), listen_modes.flight(18)]
        ), 4_000_000
    return listen_modes.flight(17), 4_000_000


@pytest.mark.parametrize(
    ("mode", "mhz", "count", "scheme"),
    [
        ("ads-b", 1090, 5, "icao24"),
        ("mode-s", 1090, 9, "icao24"),
        ("uat", 978, 2, "icao24"),
        ("acars", 131, 2, "registration"),
        ("vdl2", 136, 1, "avlc"),
    ],
)
def test_private_aviation_command(tmp_path, capsys, mode, mhz, count, scheme):
    assert cli.main(["listen", "modes"]) == 0
    assert mode in capsys.readouterr().out.split(), "aviation reader not listed"
    iq, rate = _recording(mode)
    source = tmp_path / "recordings"
    # Keep AM and shaped symbol peaks inside the signed 16-bit recording range.
    samples = np.pad(iq / (2 * np.abs(iq).max()), 1000).astype("c8")
    write_scene(source, "test", samples, mhz * 1_000_000, rate)
    db = tmp_path / "private.db"
    args = [
        "listen",
        str(mhz),
        "--mode",
        mode,
        "--data",
        str(tmp_path),
        "--out",
        str(tmp_path / "out"),
        "--database",
        str(db),
    ]
    assert cli.main(args) == 1
    assert not db.exists()
    assert cli.main([*args, "--save-data"]) == 0
    with closing(sqlite3.connect(db)) as conn:
        rows = conn.execute(
            "SELECT protocol,passed,check_kind,fields FROM messages ORDER BY sample_offset"
        ).fetchall()
        fixes = conn.execute("SELECT format,latitude,longitude,altitude FROM positions").fetchall()
    assert len(rows) == count
    assert all(protocol == mode and passed and check for protocol, passed, check, _ in rows)
    fields = [json.loads(row[-1]) for row in rows]
    assert fields[0]["parties"][0]["scheme"] == scheme
    data = [row["decoded"] for row in fields]
    if mode == "vdl2":
        assert not fixes and data[0]["type"] == "XID"
        assert not {"text", "frame_hex", "icao"}.intersection(data[0])
    elif mode == "acars":
        assert fixes == [(mode, -1 / 2, -1 / 4, None)]
        assert data[0]["text"].endswith(",TEST") and data[1]["direction"] == "uplink"
    elif mode == "uat":
        assert fixes == [(mode, -180 / 8, -360 / 4, pytest.approx(304.8))]
        assert data[1] == {
            "type": "uat",
            "variant": "fis-b",
            "slot_id": 7,
            "products": [{"product_id": 413, "segmented": False}],
        }
    else:
        assert fixes == [
            (mode, pytest.approx(-360 / 8), pytest.approx(-3 * 360 / 8), pytest.approx(3048))
        ]
        assert data[-5]["callsign"] == "TEST1"
        if mode == "mode-s":
            assert rows[0][2] == "CRC-24/PI" and "frame_hex" not in data[0]
            assert data[2] == {"df": 5, "type": "mode-s"}
            assert data[3] == {"df": 5, "type": "mode-s", "squawk": "1234"}
