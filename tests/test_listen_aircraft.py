"""Wide aviation channels through the command, from invented RF to the private store."""

import json
import sqlite3
from contextlib import closing

import numpy as np
import pytest

from airsweeper import cli
from airsweeper.synth import listen_modes, uat
from airsweeper.synth.scene import write_scene
from tests.uat_frames import FIS_B_FRAME, ground_frame

_UAT_AIR_FRAME = bytes.fromhex("00 01 02 03 E0 00 01 80 00 01 05 19 10 A4 0F 80 00 00")


def _recording(mode):
    if mode == "uat":
        # Basic ADS-B: -40 knots north and 30 east, on top of the ordinary invented fix.
        word = _UAT_AIR_FRAME + uat.rs_parity(_UAT_AIR_FRAME, 12)
        return np.concatenate([uat._burst(uat.UAT_AIR, word), ground_frame(FIS_B_FRAME)]), uat.RATE
    if mode == "mode-s":
        return np.concatenate(
            [listen_modes.replies(repeat=True), listen_modes.flight(18)]
        ), 4_000_000
    return listen_modes.flight(17), 4_000_000


@pytest.mark.parametrize(
    ("mode", "mhz", "count"), [("ads-b", 1090, 5), ("mode-s", 1090, 9), ("uat", 978, 2)]
)
def test_private_aviation_command(tmp_path, capsys, mode, mhz, count):
    assert cli.main(["listen", "modes"]) == 0
    assert mode in capsys.readouterr().out.split(), "aviation reader not listed"
    iq, rate = _recording(mode)
    samples = np.pad(iq / (2 * np.abs(iq).max()), 1000).astype("c8")
    write_scene(tmp_path / "recordings", "test", samples, mhz * 1_000_000, rate)
    db = tmp_path / "private.db"
    args = ["listen", str(mhz), "--mode", mode, "--data", str(tmp_path)]
    args += ["--out", str(tmp_path / "out"), "--database", str(db)]
    assert cli.main(args) == 1
    assert not db.exists()
    assert cli.main([*args, "--save-data"]) == 0
    with closing(sqlite3.connect(db)) as conn:
        rows = conn.execute(
            "SELECT protocol,passed,check_kind,fields FROM messages ORDER BY sample_offset"
        ).fetchall()
        fixes = conn.execute("SELECT format,latitude,longitude,altitude FROM positions").fetchall()
        movement = conn.execute("SELECT speed,course FROM positions").fetchone()
        raw = conn.execute("SELECT raw FROM messages ORDER BY sample_offset").fetchall()
    assert len(rows) == count
    assert all(protocol == mode and passed and check for protocol, passed, check, _ in rows)
    fields = [json.loads(row[-1]) for row in rows]
    assert fields[0]["parties"][0]["scheme"] == "icao24"
    data = [row["decoded"] for row in fields]
    if mode == "uat":
        assert fixes == [(mode, -180 / 8, -360 / 4, pytest.approx(304.8))]
        assert movement == pytest.approx((92.6, 143.1301))
        assert raw == [(_UAT_AIR_FRAME,), (FIS_B_FRAME,)]
        assert data[0]["frame_hex"] == _UAT_AIR_FRAME.hex()
        assert data[1] == {
            "type": "uat",
            "variant": "fis-b",
            "slot_id": 7,
            "products": [{"product_id": 413, "segmented": False}],
            "frame_hex": FIS_B_FRAME.hex(),
        }
    else:
        assert fixes == [
            (mode, pytest.approx(-360 / 8), pytest.approx(-3 * 360 / 8), pytest.approx(3048))
        ]
        assert data[-5]["callsign"] == "TEST1"
        if mode == "mode-s":
            assert rows[0][2] == "CRC-24/PI" and "frame_hex" not in data[0]
            for reply in data[2:4]:
                assert reply["df"] == 5 and reply["type"] == "mode-s"
                assert reply["icao"] == data[1]["icao"]
                assert reply["parties"] == data[1]["parties"]
            assert data[2]["frame_hex"] == data[3]["frame_hex"]
            assert "squawk" not in data[2] and data[3]["squawk"] == "1234"
