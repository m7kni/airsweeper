"""Synthetic D-STAR through the CLI and the single-channel reader."""

import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime

import numpy as np
import pytest

from airsweeper import cli
from airsweeper.listen import decode_channel
from airsweeper.listen.dstar import frames
from airsweeper.listen.recordings import Cut
from airsweeper.synth.dstar import channel
from airsweeper.synth.hdlc import fcs
from airsweeper.synth.scene import write_scene


def test_dstar(tmp_path):
    write_scene(tmp_path / "recordings", "demo", channel(), 440000000, 48000)
    path = tmp_path / "out" / "listen.db"
    args = [
        "listen",
        "440",
        "--mode",
        "dstar-data",
        "--data",
        str(tmp_path),
        "--out",
        str(path.parent),
        "--database",
        str(path),
    ]
    assert cli.main(args) == 1
    for _ in range(2):
        assert cli.main([*args, "--save-data"]) == 0
        with closing(sqlite3.connect(path)) as db:
            rows = db.execute(
                "select fields from messages where protocol='dstar' and passed=1 order by utc"
            ).fetchall()
            head, report, text = [json.loads(row[0])["decoded"] for row in rows]
            assert head["source"] == "TEST1" and head["suffix"] == "TST2"
            assert head["destination"] == "CQCQCQ"
            assert report["type"] == "dprs" and text["text"] == "HELLO FROM TEST"
            assert db.execute("select latitude,longitude from positions").fetchall() == [
                pytest.approx((1 + 2.5 / 60, 2 + 3.25 / 60))
            ]


@pytest.mark.parametrize(
    "extension,damaged,expected",
    [
        (b">090/010/A=001000", False, {"altitude": 304.8, "speed": 18.52, "course": 90}),
        (b">360/000/A=000000", False, {"altitude": 0, "speed": 0, "course": 0}),
        (b">", False, {}),
        (b"_090/010", False, {}),  # Weather reports carry wind, not station motion.
        (b">999/010/A=0010000", False, {}),
        (b">090/010/A=001000", True, None),
    ],
    ids=["motion", "zero-and-north", "absent", "weather", "malformed", "bad-crc"],
)
def test_dprs_motion_reaches_positions(tmp_path, extension, damaged, expected):
    # D-PRS GPS-A wraps an APRS report in a CRC16. APRS 1.01 data extensions
    # use ccc/sss in degrees and knots, and /A= in feet.
    body = b"TEST1>TEST2:!0102.50N/00203.25E" + extension + b"\r"
    checksum = int.from_bytes(fcs(body), "little") ^ int(damaged)
    iq = channel(sentence=f"$$CRC{checksum:04X},".encode() + body)
    cut = Cut(
        tmp_path / "invented.iq", datetime(2025, 1, 1, tzinfo=UTC), 48000, 440000000,
        48000, "cf32_le", 1, 0, None, (),
    )  # fmt: skip
    batch = decode_channel(cut, cut.centre, iq, "dstar-data", work=tmp_path)
    reports = [row for row in batch.messages if row["decoded"]["type"] == "dprs"]
    if expected is None:
        assert not batch.positions and not reports
        return
    (position,) = batch.positions
    (report,) = reports
    assert report["passed"] and report["check"] == "D-PRS CRC16"
    assert position["format"] == "dstar-dprs"
    assert (position["latitude"], position["longitude"]) == pytest.approx(
        (1 + 2.5 / 60, 2 + 3.25 / 60)
    )
    motion = {key: position[key] for key in ("altitude", "speed", "course") if key in position}
    assert motion == pytest.approx(expected), "missing checked D-PRS altitude or motion"


def test_dstar_controls():
    iq = channel(bad=True)
    assert [f["type"] for _, f in frames(iq)] == ["header", "slow-text"]
    assert not list(frames(np.random.default_rng(3).permutation(iq)))
    assert not list(frames((iq * np.exp(0.5j * np.pi * np.arange(iq.size))).astype("c8")))


@pytest.mark.parametrize(
    "body,valid",
    [
        (b"GPGGA,124500,0102.50,S,00203.25,W,1,06,1.1,12.3,M,-1.5,M,,", True),
        (b"GNRMC,124500,A,0102.50,S,00203.25,W,1.2,54.0,020101,,,A", True),
        (b"GPRMC,124500,V,0102.50,S,00203.25,W,1.2,54.0,020101,,,N", False),
        (b"GPGGA,124500,0162.50,S,00203.25,W,1,06,1.1,12.3,M,-1.5,M,,", False),
    ],
)
def test_nmea_across_superframes(body, valid):
    from functools import reduce
    from operator import xor

    check = reduce(xor, body)
    for bad in (0, 1):
        data = b"$" + body + f"*{check ^ bad:02X}\r".encode()
        reports = [f for _, f in frames(channel(sentence=data)) if f["type"] == "nmea"]
        if bad:
            assert reports == []
            continue
        (report,) = reports
        assert report["frame_hex"] == data.hex()
        assert report["measurements"]
        assert ("latitude" in report) == valid
        if valid:
            assert report["latitude"] == pytest.approx(-1 - 2.5 / 60)
            assert report["longitude"] == pytest.approx(-2 - 3.25 / 60)


def test_dstar_dprs_weather_measurements_persist(tmp_path):
    from airsweeper import listen_store

    body = b"TEST1>TEST2:!0102.50N/00203.25E_090/010t020\r"
    checksum = int.from_bytes(fcs(body), "little")
    iq = channel(sentence=f"$$CRC{checksum:04X},".encode() + body)
    cut = Cut(
        tmp_path / "invented.iq",
        datetime(2025, 1, 1, tzinfo=UTC),
        48000,
        440000000,
        48000,
        "cf32_le",
        1,
        0,
        None,
        (),
    )
    batch = decode_channel(cut, cut.centre, iq, "dstar-data", work=tmp_path)
    reports = [row for row in batch.messages if row["decoded"]["type"] == "dprs"]
    assert len(reports) == 1
    readings = {item["name"]: item["value"] for item in reports[0]["decoded"]["measurements"]}
    assert readings["temperature"] == 20 and readings["wind_speed"] == 10
    assert batch.positions and batch.positions[0]["latitude"] == pytest.approx(1 + 2.5 / 60)
    with listen_store.run(tmp_path / "dstar.db", {}) as (db, run):
        listen_store.write(
            db,
            run,
            tmp_path,
            [("messages", row) for row in batch.messages],
            {"path": "x"},
        )
        (saved,) = db.execute("select fields from messages where frame_type='dprs'").fetchall()
    import json

    decoded = json.loads(saved[0])["decoded"]
    assert {item["name"]: item["value"] for item in decoded["measurements"]}["temperature"] == 20
    assert decoded["frame_hex"]


def test_dstar_dprs_non_position_message_retained_and_stored(tmp_path):
    from airsweeper import listen_store

    body = b"TEST1>TEST2::TEST3    :hello\r"
    checksum = int.from_bytes(fcs(body), "little")
    iq = channel(sentence=f"$$CRC{checksum:04X},".encode() + body)
    cut = Cut(
        tmp_path / "invented.iq",
        datetime(2025, 1, 1, tzinfo=UTC),
        48000,
        440000000,
        48000,
        "cf32_le",
        1,
        0,
        None,
        (),
    )
    batch = decode_channel(cut, cut.centre, iq, "dstar-data", work=tmp_path)
    assert not batch.positions
    (report,) = [row for row in batch.messages if row["decoded"]["type"] == "dprs"]
    decoded = report["decoded"]
    assert report["passed"] and report["check"] == "D-PRS CRC16"
    assert decoded["text"] == body[:-1].decode() and decoded["frame_hex"]
    assert [(item["role"], item["value"]) for item in decoded["parties"]] == [
        ("source", "TEST1"),
        ("destination", "TEST2"),
    ]
    with listen_store.run(tmp_path / "dstar.db", {}) as (db, run):
        listen_store.write(
            db,
            run,
            tmp_path,
            [("messages", row) for row in batch.messages],
            {"path": "x"},
        )
        (saved,) = db.execute("select fields from messages where frame_type='dprs'").fetchall()
    stored = json.loads(saved[0])["decoded"]
    assert stored["text"] == body[:-1].decode() and stored["frame_hex"]
    assert [(item["role"], item["value"]) for item in stored["parties"]] == [
        ("source", "TEST1"),
        ("destination", "TEST2"),
    ]


def test_dstar_slow_text_latin1_and_newline():
    from airsweeper.synth import fourfsk as tx

    bits = tx.dstar_bits(np.random.default_rng(7), 63)
    chunks = (b"LINE\n", b"CAF\xe9 ", b"     ", b"     ")
    blocks = [bytes([64 + index]) + chunk for index, chunk in enumerate(chunks)]
    for superframe in (1, 2):
        for j, block in enumerate(blocks):
            pos = 79 + 660 + 96 * (superframe * 21 + 1 + j * 2) + 72
            coded = tx.low_bit_first(
                bytes(x ^ y for x, y in zip(block, b"\x70\x4f\x93" * 2, strict=True))
            )
            bits[pos : pos + 24] = coded[:24]
            bits[pos + 96 : pos + 120] = coded[24:]
    iq = tx.one_over(tx.gfsk(bits, 10, tx.RATE, 1200.0, 0.5), 1.7)
    rows = [fields for _, fields in frames(iq) if fields["type"] == "slow-text"]
    assert rows and rows[0]["text"] == "LINE\nCAF\u00e9"
    assert rows[0]["encoding"] == "latin-1" and rows[0]["frame_hex"]
