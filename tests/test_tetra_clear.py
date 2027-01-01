"""Clear TETRA SDS, Long LIP and headers beside air-interface encryption bits."""

import json
import sqlite3
from contextlib import closing

import numpy as np

from airsweeper import cli, listen_search
from airsweeper.listen import decode_channel
from airsweeper.listen.bank import TETRA_PASSBAND_HZ, channels
from airsweeper.listen.recordings import Cut, utc
from airsweeper.sigmf import FULL_SCALE, read_meta
from airsweeper.synth.scene import write_scene
from tests.test_tetra_public import _downlink, _resource, _sds


def _bits_bytes(bits):
    return bytes(int(bits[i : i + 8].ljust(8, "0"), 2) for i in range(0, len(bits), 8))


def _signed_bits(value, width):
    if value < 0:
        value += 1 << width
    return format(value, f"0{width}b")


def _long_lip_shape7(*, longitude=-1, latitude=1):
    # ETSI TS 100 392-18-1 table 6.2 and table 6.72: circle with altitude and
    # altitude accuracy, no time data, no velocity, reason for sending 20.
    bits = (
        "00001010"  # LIP protocol identifier
        + "01"
        + "0011"  # long location report extension
        + "00"  # no time data
        + "0111"  # circle with altitude and uncertainty
        + _signed_bits(longitude, 25)
        + _signed_bits(latitude, 24)
        + format(10, "06b")  # horizontal position uncertainty
        + "0"
        + format(1202, "011b")  # WGS84, 1002 m
        + format(3, "03b")  # less than 15 m
        + "000"  # no velocity
        + "0"  # no acknowledgement request
        + "0"  # reason for sending, not user data
        + format(20, "08b")
    )
    return bits, _bits_bytes(bits)


def _batch(tmp_path, iq):
    centre, rate = 440_000_000, 48_000
    write_scene(tmp_path, "invented", iq, centre, rate)
    meta = read_meta(tmp_path / "invented.sigmf-meta")
    cut = Cut(
        tmp_path / meta.file,
        utc(meta.start),
        meta.rate_hz,
        meta.centre_hz,
        meta.usable_hz or meta.rate_hz,
        meta.format,
        meta.scale * (meta.full_scale or FULL_SCALE[meta.format]),
        0,
        meta.samples,
        meta.frames,
    )
    work = tmp_path / "work"
    work.mkdir(mode=0o700)
    samples = np.concatenate(
        list(channels(cut, [centre], 1, passband_hz=TETRA_PASSBAND_HZ)), axis=1
    )[0]
    return decode_channel(cut, centre, samples, mode="tetra-bsch", work=work, database=False)


def _clear_frames():
    lip_bits, lip_data = _long_lip_shape7()
    # EN 300 392-2 tables 29.14 and 29.18: store-and-forward with an SSI
    # forward address, and an external subscriber number with '+' and odd digits.
    tl_store = b"\x82\x01\x9c\x51\x01\x02\x03\x01testmessage"
    tl_external = b"\x82\x01\x7b\x2b\x0a\xc4\x41\x23\x45\x67\x01hi"
    return [
        _resource(_sds(b"\x02\x00\xc1\x0d\x25\x00", sender=42), address=100),
        _resource(
            _sds(b"\x09\x1a" + "Ω雪🙂".encode("utf-16-be"), sender=42),
            address=5001,
        ),
        _resource(_sds(b"\x82\x04\x35\x01OK", sender=42), address=100),
        _resource(_sds(tl_store, sender=42), address=5001),
        _resource(_sds(tl_external, sender=42), address=5001),
        _resource(
            _sds(b"\x02\x01Hello", sender=42, optional=_external_subscriber_optional("+441234567")),
            address=100,
        ),
        _resource(_sds(lip_data, sender=42, bits=len(lip_bits)), address=100),
    ]


def _clear_headers():
    call = f"{29:014b}"
    # D-LOCATION UPDATE COMMAND with cipher control and 10 ciphering bits.
    mm_command = "001" + "0110" + "1" + "1" + "0000000000" + "0"
    # D-SETUP basic service bit 4 (encryption flag), D-TX-GRANTED encryption
    # control, and a MAC-RESOURCE header with air-interface encryption mode 1.
    setup = "00111" + call + "000100" + "00000100" + "01000100"
    setup_enc = setup[:28] + "1" + setup[29:]
    grant = "01011" + call + "010000"
    grant_enc = grant[:-3] + "100"
    return [
        _resource(mm_command, address=42),
        _resource("010" + setup_enc, address=42),
        _resource("010" + grant_enc, address=42),
        _resource("01000110" + call + "001010", address=42, encrypted=True),
    ]


def _external_subscriber_optional(number):
    # EN 300 392-2 tables 14.13 and 14.59: O-bit, M-bit, Type 3 identifier 2,
    # length in bits, 4-bit digits, then the closing M-bit.
    body = "".join(format("0123456789*#+".index(char), "04b") for char in number)
    return "1" + "1" + "0010" + format(len(body), "011b") + body + "0"


def test_tetra_clear_sds_long_lip_and_headers_decoded(tmp_path):
    batch = _batch(tmp_path, _downlink(*_clear_frames(), *_clear_headers()))
    messages = [row["decoded"] for row in batch.messages]
    positions = [row["decoded"] for row in batch.positions]

    texts = {row["text"]: row for row in messages if "text" in row}
    assert set(texts) == {"A^£", "Ω雪🙂", "OK", "testmessage", "hi", "Hello"}
    addressed = texts["A^£"]
    assert addressed["protocol_id"] == 2 and addressed["destination"] == 100
    assert addressed["source"] == 42 and addressed["certainty"] == "decoded"
    assert addressed["frame_hex"] and addressed["data_hex"]
    assert {"scheme": "tetra-ssi", "role": "sender", "value": "42"} in addressed["parties"]
    assert {"scheme": "tetra-ssi", "role": "receiver", "value": "100"} in addressed["parties"]
    group = texts["Ω雪🙂"]
    assert group["protocol_id"] == 9 and group["text_coding"] == 26
    assert group["destination"] == 5001 and group["frame_hex"]
    assert {"scheme": "tetra-ssi", "role": "receiver", "value": "5001"} in group["parties"]
    delivery = texts["OK"]
    assert delivery["protocol_id"] == 130 and delivery["text_coding"] == 1
    assert delivery["message_reference"] == 0x35
    assert delivery["delivery_report_request"] == 1 and delivery["short_form_report"] is True
    assert delivery["frame_hex"]
    stored = texts["testmessage"]
    assert stored["protocol_id"] == 130 and stored["destination"] == 5001
    assert stored["delivery_report_request"] == 0 and stored["short_form_report"] is True
    assert stored["message_reference"] == 0x9C
    assert stored["store_forward_control"] == {
        "validity_period": 10,
        "forward_address_type": "ssi",
        "forward_address_ssi": 0x010203,
    }
    assert stored["frame_hex"] and stored["data_hex"]
    external = texts["hi"]
    assert external["store_forward_control"] == {
        "validity_period": 5,
        "forward_address_type": "external-subscriber-number",
        "forward_subscriber_number": "+441234567",
    }
    optional = texts["Hello"]
    assert optional["external_subscriber_number"] == "+441234567"
    assert optional["optional_elements"] is True and optional["certainty"] == "decoded"
    assert optional["frame_hex"] and optional["data_hex"]

    assert positions
    fix = positions[0]
    assert fix["type"] == "sds" and fix["protocol_id"] == 10
    assert fix["location_shape"] == 7 and fix["position_format"] == "tetra-lip"
    assert fix["longitude"] == -360 / 2**25 and fix["latitude"] == 180 / 2**24
    assert fix["altitude_type"] == "wgs84" and fix["altitude_m"] == 1002
    assert fix["altitude_accuracy_code"] == 3 and fix["altitude_accuracy_m"] == 15
    assert fix["horizontal_uncertainty_code"] == 10 and fix["accuracy_m"] == 26.814
    assert fix["frame_hex"]

    mm = next(row for row in messages if row["type"] == "d-location-update-command")
    assert mm["cipher_control"] is True and mm["ciphering_parameters"] == 0
    assert mm["destination"] == 42 and mm["certainty"] == "decoded" and mm["frame_hex"]
    setup = next(row for row in messages if row["type"] == "d-setup")
    assert setup["basic_service"] == 20 and setup["call_id"] == 29 and setup["frame_hex"]
    grant = next(row for row in messages if row["type"] == "d-tx-granted")
    assert grant["encryption_control"] is True and grant["call_id"] == 29
    assert grant["certainty"] == "decoded" and grant["frame_hex"]
    header = next(row for row in messages if row["type"] == "mac-resource")
    assert header["encryption_mode"] == 1 and header["destination"] == 42
    assert header["encrypted"] is True and header["payload_skipped"] is True
    assert "frame_hex" not in header and "data_hex" not in header


def test_tetra_clear_sds_headers_and_long_lip_persist_through_listen(tmp_path):
    iq = _downlink(*_clear_frames(), *_clear_headers())
    write_scene(tmp_path / "recordings", "invented", iq, 440_000_000, 48_000)
    database = tmp_path / "out" / "listen.db"
    assert (
        cli.main(
            [
                "listen",
                "440",
                "--mode",
                "tetra-bsch",
                "--data",
                str(tmp_path),
                "--out",
                str(database.parent),
                "--database",
                str(database),
                "--save-data",
            ]
        )
        == 0
    )
    with closing(sqlite3.connect(database)) as db:
        saved = db.execute(
            """SELECT text,raw,fields FROM messages
            WHERE protocol='tetra' AND passed=1 AND text IS NOT NULL"""
        ).fetchall()
        assert {text for text, _, _ in saved} == {
            "A^£",
            "Ω雪🙂",
            "OK",
            "testmessage",
            "hi",
            "Hello",
        }
        for text, raw, fields in saved:
            decoded = json.loads(fields)["decoded"]
            assert decoded["text"] == text
            assert raw is not None and decoded["frame_hex"]
            assert decoded["certainty"] == "decoded" and decoded["parties"]
            assert decoded["source"] == 42 and decoded["destination"] in (100, 5001)
        typed = {text: json.loads(fields)["decoded"] for text, _, fields in saved}
        assert typed["testmessage"]["store_forward_control"]["forward_address_ssi"] == 0x010203
        assert typed["hi"]["store_forward_control"]["forward_subscriber_number"] == "+441234567"
        assert typed["Hello"]["external_subscriber_number"] == "+441234567"
        # The document projection keeps text rows as message documents.
        with closing(sqlite3.connect(database)) as docs_db:
            docs_db.row_factory = sqlite3.Row
            documents = list(listen_search._rows(docs_db, "messages"))
        message_texts = {
            json.loads(body).get("text")
            for *_, kind, _, _, _, body, _, _ in documents
            if kind == "message"
        }
        assert {"A^£", "Ω雪🙂", "OK", "testmessage", "hi", "Hello"} <= message_texts
        position = db.execute(
            """SELECT format,latitude,longitude,altitude,check_kind,passed,raw IS NOT NULL
            FROM positions JOIN messages ON messages.id=positions.message
            WHERE positions.format='tetra-lip'"""
        ).fetchone()
        assert tuple(position) == (
            "tetra-lip",
            180 / 2**24,
            -360 / 2**25,
            1002.0,
            "BSCH and SCH CRC16",
            1,
            1,
        )
        headers = db.execute(
            """SELECT frame_type,json_extract(fields,'$.decoded.call_id'),
            json_extract(fields,'$.decoded.cipher_control'),
            json_extract(fields,'$.decoded.basic_service'),
            json_extract(fields,'$.decoded.encryption_control'),
            json_extract(fields,'$.decoded.encryption_mode')
            FROM messages WHERE protocol='tetra' AND passed=1"""
        ).fetchall()
        assert ("d-location-update-command", None, 1, None, None, 0) in headers
        assert ("d-setup", 29, None, 20, None, 0) in headers
        assert ("d-tx-granted", 29, None, None, 1, 0) in headers
        mac = db.execute(
            """SELECT frame_type,json_extract(fields,'$.decoded.destination'),
            json_extract(fields,'$.decoded.payload_skipped'),raw
            FROM messages WHERE protocol='tetra' AND frame_type='mac-resource' AND passed=1"""
        ).fetchall()
        assert mac and all(row == ("mac-resource", 42, 1, None) for row in mac)


def test_tetra_clear_sds_headers_and_long_lip_persist_through_harvest_retain(tmp_path):
    iq = _downlink(*_clear_frames(), *_clear_headers())
    write_scene(tmp_path / "recordings", "invented", iq, 440_000_000, 48_000)
    assert (
        cli.main(
            [
                "harvest",
                "--data",
                str(tmp_path),
                "--retain",
                "--jobs",
                "1",
                "--channel",
                "440000000:30000:listen-tetra-bsch",
                str(tmp_path / "recordings" / "invented.sigmf-meta"),
            ]
        )
        == 0
    )
    with closing(sqlite3.connect(tmp_path / "harvest.db")) as db:
        saved = db.execute(
            """SELECT text,raw,fields FROM messages
            WHERE protocol='tetra' AND passed=1 AND text IS NOT NULL"""
        ).fetchall()
        assert {text for text, _, _ in saved} == {
            "A^£",
            "Ω雪🙂",
            "OK",
            "testmessage",
            "hi",
            "Hello",
        }
        for text, raw, fields in saved:
            decoded = json.loads(fields)["decoded"]
            assert decoded["text"] == text
            assert raw is not None and decoded["frame_hex"]
            assert decoded["parties"] and decoded["source"] == 42
        typed = {text: json.loads(fields)["decoded"] for text, _, fields in saved}
        assert typed["Hello"]["external_subscriber_number"] == "+441234567"
        position = db.execute(
            """SELECT format,latitude,longitude,altitude,check_kind,passed
            FROM positions JOIN messages ON messages.id=positions.message
            WHERE positions.format='tetra-lip'"""
        ).fetchone()
        assert position == (
            "tetra-lip",
            180 / 2**24,
            -360 / 2**25,
            1002.0,
            "BSCH and SCH CRC16",
            1,
        )
        headers = db.execute(
            """SELECT frame_type,json_extract(fields,'$.decoded.call_id'),
            json_extract(fields,'$.decoded.cipher_control'),
            json_extract(fields,'$.decoded.basic_service'),
            json_extract(fields,'$.decoded.encryption_control'),
            json_extract(fields,'$.decoded.encryption_mode')
            FROM messages WHERE protocol='tetra' AND passed=1"""
        ).fetchall()
        assert ("d-location-update-command", None, 1, None, None, 0) in headers
        assert ("d-setup", 29, None, 20, None, 0) in headers
        assert ("d-tx-granted", 29, None, None, 1, 0) in headers
        assert ("mac-resource", None, None, None, None, 1) in headers


def test_tetra_clear_sds_with_optional_external_subscriber_number(tmp_path):
    # EN 300 392-2 table 14.13: clear D-SDS-DATA with O=1 and a Type 3
    # external subscriber number optional element.
    optional = _external_subscriber_optional("+441234567")
    frame = _resource(_sds(b"\x02\x01Hello", sender=42, optional=optional), address=100)
    rows = [
        row["decoded"]
        for row in _batch(tmp_path, _downlink(frame)).messages
        if row["decoded"].get("type") == "sds"
    ]
    assert rows
    message = rows[0]
    assert message["text"] == "Hello"
    assert message["protocol_id"] == 2 and message["destination"] == 100
    assert message["source"] == 42 and message["frame_hex"] and message["data_hex"]
    assert message["external_subscriber_number"] == "+441234567"
    assert message["optional_elements"] is True and message["certainty"] == "decoded"
    assert {"scheme": "tetra-ssi", "role": "sender", "value": "42"} in message["parties"]
    assert {"scheme": "tetra-ssi", "role": "receiver", "value": "100"} in message["parties"]


def test_tetra_clear_sds_malformed_optional_keeps_payload(tmp_path):
    # A truncated external subscriber number must not consume the fill marker
    # or invent digits, but the clear SDS text and frame stay retained.
    body = "".join(format("0123456789*#+".index(char), "04b") for char in "+441234567")
    optional = "1" + "1" + "0010" + format(len(body), "011b") + body[:-4]
    frame = _resource(_sds(b"\x02\x01Hello", sender=42, optional=optional), address=100)
    rows = [
        row["decoded"]
        for row in _batch(tmp_path, _downlink(frame)).messages
        if row["decoded"].get("type") == "sds"
    ]
    assert rows
    message = rows[0]
    assert message["text"] == "Hello"
    assert message["optional_elements"] is True
    assert "external_subscriber_number" not in message
    assert message["frame_hex"] and message["data_hex"]
