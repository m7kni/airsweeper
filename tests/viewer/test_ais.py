"""Invented AIS recordings through the offline commands and private stores."""

import json
import sqlite3
from contextlib import closing

import numpy as np
import pytest

from airsweeper import cli
from airsweeper.synth.scene import write_scene
from tests.test_listen_ais import RATE, SENDER, _burst, _long_range, _payload
from tests.viewer.data import servers

CENTRE = 150_000_000


def test_ais_listen_sync(tmp_path, capsys, postgres_template):
    assert cli.main(["listen", "modes"]) == 0
    assert "ais" in capsys.readouterr().out.split(), "AIS missing from listen modes"

    aircraft = _payload(
        9, (681, 12), (125, 10), (1, 1), (-1500, 28), (750, 27), (2535, 12), (12, 6), (0, 34)
    )
    voyage = _payload(
        5,
        (0, 2),
        (0, 30),
        ("TEST2", 7),
        ("TRIAL VESSEL", 20),
        (37, 8),
        (0, 30),
        (0, 4),
        (0, 20),
        (27, 8),
        ("NO SUCH PORT", 20),
        (0, 2),
    )
    rng = np.random.default_rng(1474)
    samples = (
        np.complex64(0.04)
        * rng.standard_normal((RATE, 2), dtype=np.float32).view(np.complex64).ravel()
    )
    for first, wave in (
        (RATE // 10, _burst(aircraft)),
        (RATE // 4, _burst(voyage)),
        (RATE // 2, _burst(_long_range(), damaged=True)),
        (RATE * 3 // 4, _burst(_long_range()[:-1])),
    ):
        samples[first : first + len(wave)] += wave / 2
    write_scene(tmp_path / "recordings", "invented", samples, CENTRE, RATE)
    db = tmp_path / "listen.db"
    args = [
        "listen",
        str(CENTRE / 1e6),
        "--mode",
        "ais",
        "--data",
        str(tmp_path),
        "--out",
        str(tmp_path / "out"),
        "--database",
        str(db),
    ]
    assert cli.main(args) == 1 and not db.exists()
    capsys.readouterr()
    assert cli.main([*args, "--save-data"]) == 0
    captured = capsys.readouterr()
    assert not any(
        value in captured.out + captured.err for value in (SENDER, "TEST2", voyage.hex())
    )

    with closing(sqlite3.connect(db)) as conn:
        rows = conn.execute(
            "SELECT passed,check_kind,protocol,raw,fields FROM messages ORDER BY raw"
        ).fetchall()
        assert [(a, b, c, d) for a, b, c, d, _ in rows] == [
            (1, "HDLC CRC-16 FCS", "ais", voyage),
            (1, "HDLC CRC-16 FCS", "ais", aircraft),
        ]
        assert json.loads(rows[0][4])["decoded"]["destination"] == "NO SUCH PORT"
        [(fmt, *position)] = conn.execute(
            "SELECT format,latitude,longitude,altitude,speed,course FROM positions"
        )
        assert fmt == "ais"
        assert position == pytest.approx([0.00125, -0.0025, 681, 231.5, 253.5])

    with servers.copy(postgres_template, "ais_test") as own, servers.connect(own) as pg:
        dsn = tmp_path / "search-dsn"
        dsn.touch(mode=0o600)
        dsn.write_text(own)
        assert cli.main(["listen", "sync", "--dsn-file", str(dsn), "--database", str(db)]) == 0
        [(fmt, scheme, sender, *position)] = pg.execute("""
            SELECT x.format, p.scheme, p.value, ST_Y(geog::geometry), ST_X(geog::geometry),
                   x.altitude_m, x.speed_kmh, x.course_deg
              FROM radio.position x JOIN radio.party p ON p.id=x.party_id
        """).fetchall()
        assert (fmt, scheme, sender) == ("ais", "mmsi", SENDER)
        assert position == pytest.approx([0.00125, -0.0025, 681, 231.5, 253.5])
        assert pg.execute(
            """
            SELECT p.scheme, p.value, a.role FROM radio.event_party a JOIN radio.party p ON p.id=a.party_id
            JOIN radio.event e ON e.id=a.event_id WHERE e.raw=%s ORDER BY p.scheme
        """,
            (voyage,),
        ).fetchall() == [("callsign", "TEST2", "sender"), ("mmsi", SENDER, "sender")]
        [(unit, scheme, sender, draught)] = pg.execute("""
            SELECT m.unit, p.scheme, p.value, m.value FROM radio.measurement m
            JOIN radio.party p ON p.id=m.party_id WHERE m.name='draught'
        """).fetchall()
        assert (unit, scheme, sender) == ("m", "mmsi", SENDER)
        assert draught == pytest.approx(2.7)
        assert pg.execute("SELECT checked::text,raw FROM radio.event ORDER BY raw").fetchall() == [
            ("passed", voyage),
            ("passed", aircraft),
        ]


def test_ais_harvest_owns_crossing_frame(tmp_path):
    payload = _long_range()
    samples = np.zeros(RATE * 61, np.complex64)
    # The opening flag belongs to the last millisecond of the first minute.
    # Only the lookahead can finish this frame, and the next cut must not repeat it.
    first = 60 * RATE - 32 * 5 - RATE // 1000
    wave = _burst(payload)
    samples[first : first + len(wave)] = wave / 2
    source = tmp_path / "source"
    write_scene(source, "invented", samples, CENTRE, RATE)
    out = tmp_path / "harvest"
    assert (
        cli.main(
            [
                "harvest",
                "--data",
                str(out),
                "--retain",
                "--jobs",
                "1",
                "--channel",
                f"{CENTRE}:15000:packet-ais",
                str(source),
            ]
        )
        == 0
    ), "packet-ais unavailable in harvest"
    with closing(sqlite3.connect(out / "harvest.db")) as conn:
        [(passed, raw, fields)] = conn.execute(
            "SELECT passed,raw,fields FROM messages WHERE protocol='ais'"
        )
        assert (passed, raw) == (1, payload)
        assert json.loads(fields)["sample_offset"] == pytest.approx(first + 32 * 5, abs=10)
        [(fmt, latitude, longitude, speed, course)] = conn.execute(
            "SELECT format,latitude,longitude,speed,course FROM positions"
        )
        assert fmt == "ais"
        assert [latitude, longitude, speed, course] == pytest.approx([0.02, -0.005, 22.224, 227])
