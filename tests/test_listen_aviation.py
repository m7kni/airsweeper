"""Invented aviation recordings through the listen command and private database."""

import json
import sqlite3
from contextlib import closing

import numpy as np
import pytest

from airsweeper import cli
from airsweeper.synth.scene import write_scene

_XID = bytes.fromhex("aaaaaaaa cccccccd bf 82 80 0004 03 02 0000")


def _recording(mode):
    from airsweeper.synth import acars, vdlreader

    if mode == "acars":
        return np.concatenate([acars.burst(acars.position()), acars.burst(None, bid="A")]), 48000
    return vdlreader.burst(_XID), vdlreader.RATE


@pytest.mark.parametrize(
    ("mode", "mhz", "count", "scheme"),
    [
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
        raw = conn.execute("SELECT raw FROM messages ORDER BY sample_offset").fetchall()
    assert len(rows) == count
    assert all(protocol == mode and passed and check for protocol, passed, check, _ in rows)
    fields = [json.loads(row[-1]) for row in rows]
    assert fields[0]["parties"][0]["scheme"] == scheme
    data = [row["decoded"] for row in fields]
    if mode == "vdl2":
        assert not fixes
        assert raw == [(_XID,)]
        assert data == [
            {
                "type": "XID",
                "control": 0xBF,
                "information_octets": 8,
                "parties": [
                    {"role": "sender", "scheme": "avlc", "value": "cccccccd"},
                    {"role": "receiver", "scheme": "avlc", "value": "aaaaaaaa"},
                ],
                "groups": [{"group": 0x80, "parameters": [3]}],
                "frame_hex": _XID.hex(),
            }
        ]
    else:
        assert fixes == [(mode, -1 / 2, -1 / 4, None)]
        assert data[0]["text"].endswith(",TEST") and data[1]["direction"] == "uplink"
