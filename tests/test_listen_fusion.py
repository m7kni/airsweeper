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


def test_fusion(tmp_path):
    gps = bytes.fromhex("01 22 62 00 00 30 31 30 52 55 30 78 5b 35 00 00 00 00 03")
    iq = channel(
        frame(0, NAMES, kind=0),
        *(frame(i, b" " * 10) for i in range(6)),
        frame(6, gps[:10]),
        frame(7, gps[10:] + bytes([sum(gps) % 256])),
    )
    write_scene(tmp_path / "recordings", "demo", iq, 440000000, 48000)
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
            ((latitude, longitude, position_fields),) = db.execute(
                "SELECT p.latitude,p.longitude,m.fields FROM positions p JOIN messages m ON m.id=p.message"
            ).fetchall()
            assert (latitude, longitude) == pytest.approx((1 + 2.5 / 60, 2 + 3.25 / 60))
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
        [{"scheme": "callsign", "role": "sender", "value": "EX-SOURCE"}],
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
