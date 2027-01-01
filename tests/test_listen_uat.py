"""Exercise UAT from invented RF through the private packet adapter."""

import csv
import json
import sqlite3
from contextlib import closing

import numpy as np
import pytest
from scipy.signal import resample_poly

from airsweeper import cli, listen_devices, listen_uat
from airsweeper.synth.scene import write_scene
from airsweeper.synth.uat import RATE, aircraft, ground
from tests.uat_frames import FIS_B_FRAME, ground_bytes, ground_frame

_DLAC = "~ABCDEFGHIJKLMNOPQRSTUVWXYZ~\t~\n| !\"#$%&'()*+,-./0123456789:;<=>?"


def _dlac_encode(text: str) -> bytes:
    text = text.upper()
    while len(text) % 4:
        text += "~"
    encoded = bytearray()
    for start in range(0, len(text), 4):
        chars = [_DLAC.index(char) for char in text[start : start + 4]]
        encoded.extend(
            [
                (chars[0] << 2) | ((chars[1] & 0x30) >> 4),
                ((chars[1] & 0x0F) << 4) | ((chars[2] & 0x3C) >> 2),
                ((chars[2] & 0x03) << 6) | chars[3],
            ]
        )
    return bytes(encoded)


def _apdu(product_id: int, payload: bytes, *, segmented=False, time_option=0) -> bytes:
    bits = f"000{product_id:011b}{int(segmented)}{time_option:02b}"
    if time_option >= 2:
        bits += f"{1:04b}{2:05b}"  # invented month and day
    bits += f"{3:05b}{4:06b}"  # invented hour and minute
    if time_option in (1, 3):
        bits += f"{5:06b}"
    if segmented:
        bits += f"{7:010b}{1:09b}{1:09b}"
    bits += "0" * (-len(bits) % 8)
    return bytes(int(bits[index : index + 8], 2) for index in range(0, len(bits), 8)) + payload


def _uplink_frame(apdu: bytes) -> bytes:
    frame = bytearray(432)
    frame[6] = 0x27
    frame[8:10] = ((len(apdu) << 7) | 0).to_bytes(2, "big")
    frame[10 : 10 + len(apdu)] = apdu
    return bytes(frame)


def test_mixed_channel():
    short = aircraft(errors=2)
    uplink = ground_frame(FIS_B_FRAME, errors=3)
    iq = resample_poly(np.concatenate([short, uplink, aircraft(kind=1, qualifier=1)]), 2, 5)
    first, second, third = listen_devices.packets(iq, 2_500_000, "uat")
    for row in (first, second, third):
        assert row[1] == "Reed-Solomon"
        assert row[3] == "listen_uat"
    assert second[0] - first[0] == pytest.approx(len(short) / RATE, abs=2e-6)
    assert third[0] - second[0] == pytest.approx(len(uplink) / RATE, abs=2e-6)
    report = first[2]
    assert report["parties"] == [{"role": "sender", "scheme": "icao24", "value": "010203"}]
    assert report["latitude"] == -180 / 8
    assert report["longitude"] == -360 / 4
    assert report["altitude_m"] == pytest.approx(304.8)
    assert report["altitude_source"] == "geometric"
    assert report["position_format"] == "uat"
    assert second[2] == {
        "type": "uat",
        "variant": "fis-b",
        "slot_id": 7,
        "products": [{"product_id": 413, "segmented": False}],
        "frame_hex": FIS_B_FRAME.hex(),
    }
    assert third[2]["payload_type"] == 1
    assert "icao" not in third[2]
    assert third[2]["parties"][0]["scheme"] == "uat-1"


def test_short_cut_needs_the_whole_basic_frame():
    burst = aircraft()
    # Keep four guard bits on either side, less than the sweep's search window.
    cut = burst[12 * 6 : -44 * 6]
    ((_, _, fields),) = listen_uat.read(cut, RATE, "uat")
    assert fields["payload_type"] == 0
    assert not list(listen_uat.read(cut[: -6 * 6], RATE, "uat"))


@pytest.mark.parametrize("iq", [aircraft(fix=False), aircraft(kind=31)])
def test_no_invented_fix(iq):
    ((_, _, fields),) = listen_uat.read(iq, RATE, "uat")
    assert fields["icao"] == "010203"
    assert "latitude" not in fields and "longitude" not in fields
    assert "altitude_m" not in fields


def test_no_products_from_invalid_application_data():
    frame = ground_bytes(valid=False)
    ((_, _, fields),) = listen_uat.read(ground(valid=False), RATE, "uat")
    assert fields == {
        "type": "uat",
        "variant": "ground",
        "slot_id": 7,
        "frame_hex": frame.hex(),
    }


def test_overrun_still_retains_verified_frame_and_parsed_products():
    frame = ground_bytes(overrun=True)
    ((_, _, fields),) = listen_uat.read(ground(overrun=True), RATE, "uat")
    assert fields == {
        "type": "uat",
        "variant": "fis-b",
        "slot_id": 7,
        "products": [{"product_id": 413, "segmented": False}],
        "frame_hex": frame.hex(),
    }


def test_fis_b_product_413_decodes_dlac_text_through_private_store(tmp_path):
    text = "METAR TEST 010000Z 27005KT"
    frame = _uplink_frame(_apdu(413, _dlac_encode(text)))
    ((_, check, fields),) = listen_uat.read(ground_frame(frame), RATE, "uat")
    assert check == "Reed-Solomon"
    assert fields["frame_hex"] == frame.hex()
    assert fields["text"] == text
    assert fields["products"] == [{"product_id": 413, "segmented": False, "text": text}]
    write_scene(tmp_path / "recordings", "invented", ground_frame(frame), 978_000_000, RATE)
    db = tmp_path / "result.db"
    assert (
        cli.main(
            [
                "listen",
                "978",
                "--mode",
                "uat",
                "--data",
                str(tmp_path),
                "--out",
                str(tmp_path / "out"),
                "--database",
                str(db),
                "--save-data",
            ]
        )
        == 0
    )
    with closing(sqlite3.connect(db)) as connection:
        [(stored, stored_text, raw)] = connection.execute(
            "SELECT fields,text,raw FROM messages"
        ).fetchall()
    assert json.loads(stored)["decoded"]["products"][0]["text"] == text
    assert json.loads(stored)["decoded"]["text"] == text
    assert stored_text == text
    assert raw == frame
    out = tmp_path / "text.csv"
    assert (
        cli.main(
            [
                "listen",
                "query",
                "--database",
                str(db),
                "--text",
                "METAR TEST",
                "--format",
                "csv",
                "--output",
                str(out),
            ]
        )
        == 0
    )
    with out.open() as handle:
        assert [row["text"] for row in csv.DictReader(handle)] == [text]


def test_fis_b_segmented_and_reserved_keep_frame_hex():
    segmented = _uplink_frame(_apdu(413, b"", segmented=True))
    ((_, _, fields),) = listen_uat.read(ground_frame(segmented), RATE, "uat")
    assert fields["products"] == [{"product_id": 413, "segmented": True}]
    assert fields["frame_hex"] == segmented.hex()
    ((_, _, reserved),) = listen_uat.read(aircraft(kind=31, qualifier=7), RATE, "uat")
    assert reserved["payload_type"] == 31 and reserved["frame_hex"]


def test_fis_b_twgo_text_products_decode_active_records():
    text = "AIRMET TEST 300845"
    encoded = _dlac_encode(text)
    record = bytes([0, 5 + len(encoded), 0, 0, 0x04]) + encoded
    payload = bytes([0x20, 0x10]) + _dlac_encode("TES") + bytes([0x00]) + record
    frame = _uplink_frame(_apdu(11, payload))
    ((_, _, fields),) = listen_uat.read(ground_frame(frame), RATE, "uat")
    assert fields["products"] == [{"product_id": 11, "segmented": False, "text": text}]
    assert fields["frame_hex"] == frame.hex()


@pytest.mark.parametrize("iq", [aircraft(errors=10), ground(errors=13), ground()[:-1000]])
def test_no_message_without_complete_checked_words(iq):
    assert not list(listen_uat.read(iq, RATE, "uat"))
