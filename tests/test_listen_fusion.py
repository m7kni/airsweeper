"""Generated Fusion channels through listen and its private writer."""

import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime

import numpy as np
import pytest

from airsweeper import cli
from airsweeper.listen.fusion import frames, read
from airsweeper.listen.recordings import Cut
from airsweeper.listen_metadata import normalise
from airsweeper.synth.fusion import channel, frame
from airsweeper.synth.scene import write_scene

NAMES = b"GROUP     TEST      DOWN      UP        "


def _motion_iq():
    # The checked YSF report carries 35 knots and 245 degrees in Mic-E form.
    # There is no documented YSF altitude field; the saved column must stay NULL.
    gps = bytes.fromhex("01 22 62 5f 27 30 31 30 52 55 30 78 5b 35 1f 50 49 20 03")
    return channel(
        frame(0, NAMES, kind=0),
        *(frame(i, b" " * 10) for i in range(6)),
        frame(6, gps[:10]),
        frame(7, gps[10:] + bytes([sum(gps) % 256])),
    )


def test_fusion(tmp_path):
    write_scene(tmp_path / "recordings", "demo", _motion_iq(), 440000000, 48000)
    path = tmp_path / "out" / "listen.db"
    args = [
        "listen",
        "440",
        "--mode",
        "fusion-data",
        "--data",
        str(tmp_path),
        "--out",
        str(path.parent),
        "--database",
        str(path),
    ]
    assert cli.main(args) == 1
    assert not path.exists()
    for _ in range(2):
        assert cli.main([*args, "--save-data"]) == 0
        with closing(sqlite3.connect(path)) as db:
            ((latitude, longitude, speed, course, altitude, position_fields),) = db.execute(
                """SELECT p.latitude,p.longitude,p.speed,p.course,p.altitude,m.fields
                FROM positions p JOIN messages m ON m.id=p.message"""
            ).fetchall()
            assert (latitude, longitude) == pytest.approx((1 + 2.5 / 60, 2 + 3.25 / 60))
            assert speed == pytest.approx(35 * 1.852)
            assert course == 245
            assert altitude is None
            assert json.loads(position_fields).get("parties") == [
                {"scheme": "callsign", "role": "sender", "value": "TEST"}
            ], "checked YSF position lost its transmitting callsign"
            rows = db.execute(
                "select fields,length(raw) from messages where frame_type='header'"
            ).fetchall()
            assert len(rows) == 1 and rows[0][1] == 50
            fields = json.loads(rows[0][0])["decoded"]
            assert fields["source"] == "TEST" and fields["uplink"] == "UP"
            assert {"role": "destination", "value": "GROUP", "scheme": "ysf-group"} in fields[
                "parties"
            ]
            assert db.execute(
                "select count(*) from messages where protocol='ysf' and raw is not null"
            ).fetchone() == (9,)


def test_fusion_position_sender_checks_frame_order_and_radio_id(tmp_path):
    gps = bytes.fromhex("01 22 62 00 00 30 31 30 52 55 30 78 5b 35 00 00 00 00 03")
    gps_frames = [frame(6, gps[:10]), frame(7, gps[10:] + bytes([sum(gps) % 256]))]
    header = frame(0, NAMES, kind=0)
    radio = frame(5, b"     X1234")
    iq = channel(
        header, frame(0, b" " * 10), frame(1, b"EX-SOURCE "),
        *(frame(i, b" " * 10) for i in range(2, 5)), radio, *gps_frames,
        header, radio, *gps_frames,  # the header is not part of this numbered run
        header, frame(5, b"     X1234", damage=True), *gps_frames,
    )  # fmt: skip
    cut = Cut(tmp_path / "invented.iq", datetime(2025, 1, 1, tzinfo=UTC), 48000,
              440000000, 48000, "cf32_le", 1, 0, None, ())  # fmt: skip
    fixes = read(iq, cut, cut.centre).positions
    assert [normalise(fix, "ysf", "positions").get("parties") for fix in fixes] == [
        [
            {"scheme": "callsign", "role": "sender", "value": "EX-SOURCE"},
            {"scheme": "ysf-radio", "role": "sender", "value": "X1234"},
        ],
        [{"scheme": "ysf-radio", "role": "sender", "value": "X1234"}],
        None,
    ]


def test_channel_checks():
    iq = channel(
        frame(0, NAMES[:20], mode=0),
        frame(1, NAMES[:20], mode=0, damage=True),
        frame(0, NAMES, mode=1),
        frame(0, b"A    B    C    D    ", mode=3),
    )
    rows = [item for _, item in frames(iq)]
    assert [r["variant"] for r in rows] == ["vd1", "vd1", "data-fr", "voice-fr"]
    assert rows[0]["source"] == "TEST" and "dch1_hex" not in rows[1]
    assert rows[2]["downlink"] == "DOWN" and rows[3]["relay_id"] == "C"
    assert not list(frames(channel(frame(0, NAMES[:10], damage=True))))
    assert not list(frames(np.random.default_rng(37).permutation(iq)))
    assert not list(frames((iq * np.exp(0.5j * np.pi * np.arange(len(iq)))).astype("c8")))


def test_data_fr_blocks():
    parts = [NAMES, b"A    B    C    D    " + b"1" * 20] + [bytes([n]) * 40 for n in range(2, 8)]
    first = [frame(n, p, mode=1, final=1) for n, p in enumerate(parts)]

    def final(names=NAMES):
        return [
            frame(n, p, mode=1, block=1, final=1, last=1) for n, p in enumerate((names, parts[1]))
        ]

    def payloads(wave):
        return [f for _, f in frames(channel(*wave)) if "data_hex" in f]

    (row,) = payloads(first + final())
    assert bytes.fromhex(row["data_hex"]) == b"1" * 20 + b"".join(parts[2:]) + b"1" * 20
    assert row["blocks"] == 2
    assert any(p["role"] == "source" and p["value"] == "TEST" for p in row["parties"])
    assert not payloads(first[1:] + final())
    assert not payloads(first[:4] + first[5:] + final())
    assert not payloads(first + final(b"!" * 40))
    first[6] = frame(6, parts[6], mode=1, final=1, damage=True)
    assert not payloads(first + final())


def test_fusion_gps_motion(tmp_path):
    # RadioFoundry ysf-app.md section 3 and APRS 1.01 chapter 10: 35 knots,
    # course 245 and the APRS Mic-E base-91 altitude suffix (250 ft).
    header = bytes.fromhex("01 22 62 5f 27 30 31 30 52 55 30 78 5b 35")

    def report(body):
        data = header + body + b"\x03"
        return data + bytes([sum(data) % 256])

    moving = report(bytes([31, 80, 73]) + b"\x22\x36\x5b}")
    still = report(bytes.fromhex("6c 20 1c 20"))  # 0 knots, unknown course
    damaged = moving[:-1] + bytes([moving[-1] ^ 1])
    bad_motion = report(bytes([31, 81, 118, 32]))  # raw course 390 is invalid
    north = report(bytes([31, 81, 88, 32]))  # raw course 360 is true north

    def run(payload, *, damaged_block=False):
        # VD1 (mode=0) holds 20 bytes per frame from FN 3 onward.
        chunks = [payload[i : i + 20].ljust(20, b"\x00") for i in range(0, len(payload), 20)]
        ft = 2 + len(chunks)
        seq = [frame(0, NAMES, kind=0, mode=0, last=ft)]
        for i, chunk in enumerate(chunks):
            seq.append(frame(3 + i, chunk, mode=0, last=ft, damage=damaged_block and i == 0))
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
        return read(channel(*seq), cut, cut.centre)

    batch = run(moving)
    (pos,) = batch.positions
    assert pos["speed_kmh"] == pytest.approx(35 * 1.852)
    assert pos["course_deg"] == 245 and pos["altitude_m"] == pytest.approx(250.0)
    (message,) = [row["decoded"] for row in batch.messages if "gps_hex" in row["decoded"]]
    assert (message["speed_kmh"], message["course_deg"], message["altitude_m"]) == (
        pos["speed_kmh"],
        245,
        pytest.approx(250.0),
    )
    assert message["certainty"] == "decoded"

    (stationary,) = run(still).positions
    assert stationary["speed_kmh"] == 0.0
    assert "course_deg" not in stationary and "altitude_m" not in stationary

    assert not run(damaged).positions
    assert not run(moving, damaged_block=True).positions

    (no_motion,) = run(bad_motion).positions
    assert "speed_kmh" not in no_motion and "course_deg" not in no_motion
    assert run(north).positions[0]["course_deg"] == 0

    noise = (
        np.random.default_rng(81).standard_normal(48000)
        + 1j * np.random.default_rng(82).standard_normal(48000)
    ).astype(np.complex64)
    assert not list(frames(noise))


def test_data_fr_text_decoded_and_kept_in_batch():
    body = b"DEMO DATA-FR TEXT " * 5
    parts = [NAMES, b"A    B    C    D    " + body[:20]] + [
        body[20 + index * 40 : 60 + index * 40].ljust(40, b" ") for index in range(6)
    ]
    first = [frame(n, p, mode=1, final=1) for n, p in enumerate(parts)]
    final = [
        frame(n, p, mode=1, block=1, final=1, last=1)
        for n, p in enumerate((NAMES, b"A    B    C    D    " + body[:20]))
    ]
    rows = [item for _, item in frames(channel(*(first + final))) if "data_hex" in item]
    assert len(rows) == 1
    expected = body[:20] + b"".join(parts[2:]) + body[:20]
    assert rows[0]["text"] == expected.decode("ascii")
    assert rows[0]["frame_hex"]
