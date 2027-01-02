"""Synthetic APRS reports through the private command and the sweep."""

import json
import sqlite3
from contextlib import closing

import numpy as np
import pytest

from airsweeper import cli
from airsweeper.channel import Channel
from airsweeper.detectors.base import Context
from airsweeper.detectors.hdlc import Packet9600
from airsweeper.model import Candidate, Span
from airsweeper.synth import hdlc
from airsweeper.synth.scene import write_scene


def _reports(rng):
    return [
        hdlc.address("APZTST")
        + hdlc.address("TEST1")
        + hdlc.address("TEST3", last=True)
        + b"\x03\xf0:TEST2    :hello{3",
        hdlc.ax25("000PP0", "TEST1", 3, 240, b"`" + bytes([118, 28, 28, 28, 28, 28]) + b">/"),
        hdlc.ax25("APZTST", "TEST1", 3, 240, b";EXAMPLE  *010000z0000.00N/00000.00E-"),
        hdlc.ax25("APZTST", "TEST1", 3, 240, b")ITEM!/NN!!NN!!-  !"),
        hdlc.ax25("APZTST", "TEST1", 3, 240, b"_01010000c123s004g005t010h80"),
        hdlc.ax25("APZTST", "TEST1", 3, 240, b"T#007,001,002,003,004,005,10101010"),
    ]


@pytest.mark.parametrize("mode", ["ax25", "aprs"])
def test_private_reports(tmp_path, mode):
    iq = hdlc.transmissions(np.random.default_rng(5), 3, _reports, hdlc.g3ruh, 32)
    write_scene(tmp_path / "recordings", "example", iq, 440000000, 48000)
    path = tmp_path / "private" / "listen.db"
    assert (
        cli.main(
            [
                "listen",
                "440",
                "--data",
                str(tmp_path),
                "--out",
                str(path.parent),
                "--database",
                str(path),
                "--mode",
                mode,
                "--save-data",
            ]
        )
        == 0
    )
    with closing(sqlite3.connect(path)) as db:
        rows = db.execute(
            "SELECT fields,latitude,longitude FROM messages LEFT JOIN positions ON messages.id=positions.message WHERE passed=1"
        ).fetchall()
    assert rows, "no APRS packets saved"
    results = {}
    for fields, lat, lon in rows:
        data = json.loads(fields)["decoded"]
        assert "report" in data, "missing structured APRS report"
        report = data["report"]
        results[report["kind"]] = report
        if report["kind"] == "message":
            assert [(p["role"], p["value"]) for p in data["parties"]] == [
                ("sender", "TEST1"),
                ("receiver", "TEST2"),
                ("relay", "TEST3"),
            ]
        if report["kind"] in ("mic-e", "object", "item"):
            assert (lat, lon) == pytest.approx((0, 0))
        else:
            assert lat is lon is None
    assert results["mic-e"]["course"] == 0
    assert results["object"]["name"] == "EXAMPLE"
    assert results["item"]["name"] == "ITEM"
    assert results["message"]["text"] == "hello"
    assert results["weather"]["temperature_f"] == 10
    assert results["telemetry"]["analogue"] == [1, 2, 3, 4, 5]


def test_non_report_keeps_sender_only():
    from airsweeper.listen_metadata import normalise
    from airsweeper.listen_packet import fields

    # A data type byte alone does not prove an addressed APRS message.
    raw = hdlc.ax25("TEST1", "TEST2", 3, 240, b":short")
    packet = fields(raw, 9600)
    assert packet is not None
    row = normalise({"decoded": packet}, "fx25", "messages")
    assert [p["role"] for p in row["parties"]] == ["sender"], "unexpected packet recipient"


def test_direct_aprs():
    iq = hdlc.transmissions(np.random.default_rng(7), 2, _reports, hdlc.g3ruh, 32)
    spans = (Span(0, 2),)
    candidate = Candidate(0, -7500, 7500, 0, 20, 20, 1, spans)
    channel = Channel(candidate, 48000, iq, spans, 0.001)
    assert [hit.type for hit in Packet9600().examine(channel, Context(0, 48000, 2))] == ["aprs"]


def test_aprs_mice_altitude_and_partial_packet_on_aprs_mode(tmp_path):
    from airsweeper import listen_fields

    mic_info = b"`" + bytes([118, 28, 28, 28, 28, 28]) + b">/" + b'"6[}'
    good = hdlc.ax25("000PP0", "TEST1", 3, 240, mic_info)
    bad = hdlc.ax25("APZTST", "TEST1", 3, 240, b"!0100.00N/00200.00W-090/010/A=001000")
    good_bits = hdlc.frame(good)
    bad_bits = hdlc.frame(bad)
    bad_bits[-1] ^= 1

    def wave(bits):
        stream = np.concatenate((np.tile(hdlc.FLAG, 24), bits, np.tile(hdlc.FLAG, 6)))
        return np.pad(hdlc.bell202(np.random.default_rng(6), stream), 6000).astype("c8")

    rows = list(listen_fields.packets(wave(good_bits), 48000, "ax25"))
    assert len(rows) == 1
    report = rows[0][2]["report"]
    assert report["kind"] == "mic-e" and report["altitude_m"] == pytest.approx(250.0)

    partials = list(listen_fields.packets(wave(bad_bits), 48000, "ax25", partials=True))
    assert partials and partials[0][1] is None
    assert partials[0][2]["partial_decode"]["reason"] == "check_failed"
    assert not list(listen_fields.packets(wave(bad_bits), 48000, "ax25"))

    write_scene(tmp_path / "recordings", "demo", wave(bad_bits), 440000000, 48000)
    path = tmp_path / "private" / "listen.db"
    assert (
        cli.main(
            [
                "listen",
                "440",
                "--data",
                str(tmp_path),
                "--out",
                str(path.parent),
                "--database",
                str(path),
                "--mode",
                "aprs",
                "--save-data",
            ]
        )
        == 0
    )
    with closing(sqlite3.connect(path)) as db:
        saved = db.execute("select passed,fields from messages").fetchall()
    assert saved and saved[0][0] == 0
    assert json.loads(saved[0][1])["partial_decode"]["reason"] == "check_failed"
