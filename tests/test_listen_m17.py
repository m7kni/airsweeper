"""Generated M17 SMS and link setup through the same channel as backfill."""

import json
import sqlite3
from contextlib import closing

import numpy as np
import pytest

from airsweeper import cli
from airsweeper.listen.m17 import frames
from airsweeper.synth import fourfsk as tx
from airsweeper.synth.fourfsk import make_m17
from airsweeper.synth.m17 import packet
from airsweeper.synth.scene import write_scene


def test_m17(tmp_path):
    text = "Two chunks, including a final £ sign"
    write_scene(tmp_path / "recordings", "demo", packet(text), 440000000, 48000)
    path = tmp_path / "out" / "listen.db"
    args = [
        "listen",
        "440",
        "--mode",
        "m17-data",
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
            head, data = db.execute(
                "select fields,text,raw from messages where protocol='m17' and passed=1 order by utc"
            ).fetchall()
            fields = json.loads(head[0])["decoded"]
            assert fields["source"] == "TEST1" and fields["destination"] == "TEST2"
            assert len(head[2]) == 30 and data[1] == text
            assert data[2][1:-3] == text.encode()


def test_m17_late_entry():
    # Skip the lead, preamble, setup and two stream frames. Start halfway
    # through chunk 2 so the first complete LICH cycle runs from 3 round to 2.
    iq = make_m17(np.random.default_rng(7), 4)[4800 + 4 * 1920 + 960 :]
    for signal in (iq, iq.conj(), iq[: 960 + 6 * 1920 + 100]):
        found = list(frames(signal))
        assert found, "missing late-entry link setup"
        ((sample, fields),) = found
        assert abs(sample - 960) < 10
        assert fields["type"] == "link-setup" and fields["stream"]
        assert fields["frame_hex"] == np.packbits(tx.m17_setup()).tobytes().hex()
    assert not list(frames(iq[: 960 + 5 * 1920 + 100]))


def test_m17_late_entry_bad_crc(monkeypatch):
    # Damage the checksum before Golay coding, so all six chunks still pass.
    setup = tx.m17_setup()
    setup[-1] ^= 1
    monkeypatch.setattr(tx, "m17_setup", lambda: setup)
    iq = make_m17(np.random.default_rng(7), 1)[4800 + 2 * 1920 :]
    assert not list(frames(iq))


def test_m17_checks():
    for iq in (
        packet("test", damage=True),
        packet("test", encrypted=True),
        make_m17(np.random.default_rng(2), 1),
    ):
        assert [item["type"] for _, item in frames(iq)] == ["link-setup"]
    good = packet("test")
    assert not list(frames(np.random.default_rng(12).permutation(good)))
    assert not list(frames((good * np.exp(0.5j * np.pi * np.arange(len(good)))).astype("c8")))


def _m17_ax25_iq(payload):
    bits = tx.m17_setup()[:224]
    bits[96:112] = tx.bits_of(2, 16)  # stream=0, data type=1
    setup = np.concatenate([bits, tx.bits_of(tx.crc(bits, 0x5935, 16, 0xFFFF), 16)])
    parts = [
        np.tile(tx.hex_bits("77"), 48),
        tx.m17_frame("55F7", tx.m17_code(setup, [1, *[1, 0, 1, 1] * 15])),
    ]
    data = payload
    crc = tx.crc(np.unpackbits(np.frombuffer(data, np.uint8)), 0x5935, 16, 0xFFFF)
    data += crc.to_bytes(2)
    for index in range(0, len(data), 25):
        chunk = data[index : index + 25]
        count = 32 + len(chunk) if index + 25 >= len(data) else index // 25
        body = np.concatenate(
            [
                np.unpackbits(np.frombuffer(chunk.ljust(25, b"\0"), np.uint8)),
                tx.bits_of(count, 6),
            ]
        )
        parts.append(tx.m17_frame("75FF", tx.m17_code(body, [1] * 7 + [0])))
    parts.append(np.tile(tx.hex_bits("555D"), 24))
    return tx.four_level(np.concatenate(parts), 10, tx.RATE, 800.0, tx.rrc_taps(10, 0.5, 12))


def test_m17_ax25_aprs_packet_mode_persists(tmp_path):
    from airsweeper.synth import hdlc as synth_hdlc

    info = b"!0102.50N/00203.25E_090/010t020"
    frame = synth_hdlc.ax25("APZTST", "TEST1", 3, 240, info)
    iq = _m17_ax25_iq(b"\x01" + frame + synth_hdlc.fcs(frame))
    write_scene(tmp_path / "recordings", "demo", iq, 440000000, 48000)
    path = tmp_path / "out" / "listen.db"
    assert (
        cli.main(
            [
                "listen",
                "440",
                "--mode",
                "m17-data",
                "--data",
                str(tmp_path),
                "--out",
                str(path.parent),
                "--database",
                str(path),
                "--save-data",
            ]
        )
        == 0
    )
    with closing(sqlite3.connect(path)) as db:
        rows = db.execute(
            "select fields from messages where protocol='m17' and passed=1 "
            "and json_extract(fields,'$.decoded') is not null order by utc"
        ).fetchall()
        decoded = [json.loads(row[0])["decoded"] for row in rows]
        packet = next(row for row in decoded if row.get("type") == "packet")
        assert packet["protocol"] == "ax25" and packet["protocol_id"] == 1
        assert packet["frame_hex"] and packet["ax25_hex"]
        assert (packet["source"], packet["destination"]) == ("TEST1-1", "APZTST")
        assert (packet["latitude"], packet["longitude"]) == pytest.approx(
            (1 + 2.5 / 60, 2 + 3.25 / 60)
        )
        readings = {item["name"]: item["value"] for item in packet["measurements"]}
        assert readings["temperature"] == 20
        ((latitude, longitude),) = db.execute("select latitude,longitude from positions").fetchall()
        assert (latitude, longitude) == pytest.approx((1 + 2.5 / 60, 2 + 3.25 / 60))


def test_m17_ax25_preserves_outer_and_inner_parties(tmp_path):
    from airsweeper.synth import hdlc as synth_hdlc

    frame = (
        synth_hdlc.address("DEST", command=True)
        + synth_hdlc.address("INNER", ssid=7)
        + synth_hdlc.address("RELAY", last=True)
        + bytes([3, 240])
        + b"hello"
    )
    iq = _m17_ax25_iq(b"\x01" + frame + synth_hdlc.fcs(frame))
    write_scene(tmp_path / "recordings", "demo", iq, 440000000, 48000)
    path = tmp_path / "out" / "listen.db"
    assert (
        cli.main(
            [
                "listen",
                "440",
                "--mode",
                "m17-data",
                "--data",
                str(tmp_path),
                "--out",
                str(path.parent),
                "--database",
                str(path),
                "--save-data",
            ]
        )
        == 0
    )
    with closing(sqlite3.connect(path)) as db:
        rows = db.execute(
            "select fields from messages where protocol='m17' and passed=1 "
            "and json_extract(fields,'$.decoded.type')='packet'"
        ).fetchall()
    (fields,) = rows
    stored = json.loads(fields[0])
    for parties in (stored.get("parties", []), stored["decoded"]["parties"]):
        labels = {(item["role"], item["value"]) for item in parties}
        assert {
            ("destination", "TEST2"),
            ("source", "TEST1"),
            ("receiver", "DEST"),
            ("relay", "RELAY"),
            ("sender", "INNER-7"),
        } <= labels


def test_m17_aprs_addressed_message_recipient_party_persists(tmp_path):
    from airsweeper.synth import hdlc as synth_hdlc

    frame = synth_hdlc.ax25("APZTST", "TEST1", 3, 240, b":TEST3    :hello")
    iq = _m17_ax25_iq(b"\x01" + frame + synth_hdlc.fcs(frame))
    write_scene(tmp_path / "recordings", "demo", iq, 440000000, 48000)
    path = tmp_path / "out" / "listen.db"
    assert (
        cli.main(
            [
                "listen",
                "440",
                "--mode",
                "m17-data",
                "--data",
                str(tmp_path),
                "--out",
                str(path.parent),
                "--database",
                str(path),
                "--save-data",
            ]
        )
        == 0
    )
    with closing(sqlite3.connect(path)) as db:
        rows = db.execute(
            "select fields,text from messages where protocol='m17' and passed=1 "
            "and json_extract(fields,'$.decoded.type')='packet'"
        ).fetchall()
    (fields, text) = rows[0]
    stored = json.loads(fields)
    recipient = {"scheme": "callsign", "role": "receiver", "value": "TEST3"}
    for parties in (stored.get("parties", []), stored["decoded"]["parties"]):
        assert recipient in parties
        assert {"scheme": "callsign", "role": "receiver", "value": "APZTST"} in parties
    assert stored["decoded"]["report"]["receiver"] == "TEST3"
    assert stored["decoded"]["report"]["text"] == "hello"
    assert stored["decoded"]["text"] == text == "hello"
    output = tmp_path / "search.csv"
    assert (
        cli.main(
            [
                "listen",
                "query",
                "--database",
                str(path),
                "--protocol",
                "m17",
                "--text",
                "hello",
                "--format",
                "csv",
                "--output",
                str(output),
            ]
        )
        == 0
    )
    assert "hello" in output.read_text()
