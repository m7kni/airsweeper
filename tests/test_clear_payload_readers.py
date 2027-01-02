"""Invented single-channel IQ for the public payload reader entry points."""

import json
from datetime import UTC, datetime
from importlib import import_module
from uuid import UUID

import numpy as np
import pytest

from airsweeper.synth.base import gfsk


def _remainder(value, divisor):
    """Polynomial long division, independent of serial CRC/checker loops."""
    while value.bit_length() >= divisor.bit_length():
        value ^= divisor << (value.bit_length() - divisor.bit_length())
    return value


def _bits(value, width):
    return [int(bit) for bit in f"{value:0{width}b}"]


def _ble_payload_frame(channel, payload, *, corrupt=False, kind=2):
    pdu = bytes([kind | 0x40, len(payload)]) + payload
    data = np.unpackbits(np.frombuffer(pdu, np.uint8), bitorder="little").tolist()
    stream = int("".join(map(str, data)), 2)
    check = _remainder((stream << 24) ^ (0x555555 << len(data)), 0x100065B)
    crc = _bits(check, 24)
    checked = data + crc
    if corrupt:
        checked[-5] ^= 1
    register = [1, *_bits(channel, 6)]
    for k in range(len(checked)):
        out = register.pop()
        checked[k] ^= out
        register.insert(0, out)
        register[4] ^= out
    prefix = np.unpackbits(np.array([0xAA, 0xD6, 0xBE, 0x89, 0x8E], np.uint8), bitorder="little")
    iq = gfsk(np.array([*prefix, *checked], np.uint8), 4, 4_000_000, 250_000, 0.5)
    return np.pad(iq, (173, 4096)), pdu + np.packbits(crc, bitorder="little").tobytes()


def _ble_frame(channel, ad, *, corrupt=False, kind=2):
    address = bytes(range(18, 24))
    return _ble_payload_frame(channel, address + ad, corrupt=corrupt, kind=kind)


def _ad_element(kind, body):
    return bytes([len(body) + 1, kind]) + body


def _ruuvi_format5_ad(mac):
    payload = (
        b"\x99\x04\x05"
        + (2350).to_bytes(2, "big")
        + (5680).to_bytes(2, "big")
        + (101325 - 50000).to_bytes(2, "big")
        + bytes(6)
        + (((2000 >> 5) << 5) | 5).to_bytes(2, "big")
        + b"\x07\x00\x09"
        + mac
    )
    return _ad_element(0xFF, payload)


def _ble_store_rows(tmp_path, ad, name):
    from airsweeper import listen_store
    from airsweeper.listen import decode_channel
    from airsweeper.listen.recordings import Cut

    iq, frame = _ble_frame(38, ad)
    iq = iq.astype(np.complex64)
    cut = Cut(
        tmp_path / f"{name}.sigmf-data",
        datetime(2026, 1, 1, tzinfo=UTC),
        4_000_000,
        2_426_000_000,
        1_000_000,
        "ci16_le",
        1.0,
        0,
        iq.size,
        (),
        "synthetic",
    )
    batch = decode_channel(cut, 2_426_000_000, iq, "ble-adv", work=tmp_path)
    with listen_store.run(tmp_path / f"{name}.db", {}) as store:
        listen_store.save_batch(store, tmp_path, cut.recording(), "ble", vars(batch))
        db, _ = store
        return db.execute("SELECT encrypted, raw, text, fields FROM messages").fetchall(), frame


def _ble_harvest_messages(tmp_path, ad, name):
    from airsweeper.harvest import decode, parse
    from airsweeper.synth.scene import write_scene

    iq, _ = _ble_frame(38, ad)
    rate, hz = 4_000_000, 2_426_000_000
    iq = np.pad(iq, (rate // 25, rate // 10)).astype(np.complex64)
    folder = tmp_path / "recordings"
    meta = write_scene(folder, name, iq, hz, rate)
    requests = parse([f"{hz}:1000000:packet-ble-adv"])
    work = decode.Work(folder / f"{name}.sigmf-meta", meta, requests, 0, False, tmp_path, True)
    rows, errors, _, _ = decode.scan(work, None)
    assert not errors
    [result] = rows.values()
    return [event for kind, event in result.output if kind == "messages"]


@pytest.mark.parametrize(
    ("channel", "centre"), [(37, 2_402_000_000), (38, 2_426_000_000), (39, 2_480_000_000)]
)
def test_ble_public_advertisement(channel, centre):
    read = import_module("airsweeper.listen_ble").read
    vendor = b"\xff\xff"
    service128 = UUID(int=0x1020304050604070809000A0B0C0D0E0)
    ad = b"\x03\xff" + vendor + b"\x11\x07" + service128.bytes[::-1] + b"\x03\x09QA\x02\x0a\xfc"
    iq, frame = _ble_frame(channel, ad)
    [(delay, check, row)] = read(iq, 4_000_000, "ble-adv", centre_hz=centre)
    assert delay == pytest.approx(173 / 4_000_000, abs=1e-6)
    assert check == "BLE CRC-24"
    assert row == {
        "certainty": "decoded",
        "pdu_type": "ADV_NONCONN_IND",
        "channel": channel,
        "adva": "17:16:15:14:13:12",
        "tx_address_type": "random",
        "parties": [{"scheme": "ble-addr", "role": "sender", "value": "17:16:15:14:13:12"}],
        "manufacturer_id": 0xFFFF,
        "service_uuids": [str(service128)],
        "local_name": "QA",
        "tx_power_dbm": -4,
        "frame_hex": frame.hex(),
    }


def test_ble_ad_variants_and_rejections():
    read = import_module("airsweeper.listen_ble").read

    def receive(*args, **kw):
        return list(
            read(_ble_frame(38, *args, **kw)[0], 4_000_000, "ble-adv", centre_hz=2_426_000_000)
        )

    ad = b"\x05\xff\xff\xff\x2a\x4a\x03\x03\x34\x12\x05\x05\x78\x56\x34\x12\x04\x08DEV"
    iq, frame = _ble_frame(38, ad, kind=4)
    [(_, _, row)] = read(iq, 4_000_000, "ble-adv", centre_hz=2_426_000_000)
    assert row["pdu_type"] == "SCAN_RSP"
    assert row["certainty"] == "decoded"
    assert row["manufacturer_id"] == 0xFFFF
    assert row["service_uuids"] == ["1234", "12345678"]
    assert row["local_name"] == "DEV"
    assert row["frame_hex"] == frame.hex()
    assert row["parties"] == [
        {"scheme": "ble-addr", "role": "sender", "value": "17:16:15:14:13:12"}
    ]
    # Encrypted Advertising Data keeps the clear header, name and UUIDs without ciphertext.
    [(_, check, encrypted)] = receive(b"\x03\x31\x00\x01\x03\x03\x34\x12\x04\x09ENC")
    assert check == "BLE CRC-24"
    assert encrypted["adva"] == "17:16:15:14:13:12"
    assert encrypted["service_uuids"] == ["1234"]
    assert encrypted["local_name"] == "ENC"
    assert "frame_hex" not in encrypted
    assert not receive(b"\x06\x09QA")  # AD element extends past PDU
    assert not receive(b"", kind=5)  # connection request, not an advertisement
    assert not receive(b"", corrupt=True)
    assert not list(read(_ble_frame(38, b"")[0], 4_000_000, "ble-adv", centre_hz=2_402_000_000))
    iq_short = _ble_frame(38, b"")[0][: 173 + 4 * 83]
    assert not list(read(iq_short, 4_000_000, "ble-adv", centre_hz=2_426_000_000))
    # Near-miss: carrier offset far outside the BLE channel tolerance.
    iq_off = _ble_frame(38, b"")[0]
    iq_off = iq_off * np.exp(2j * np.pi * 220_000 / 4_000_000 * np.arange(iq_off.size))
    assert not list(read(iq_off, 4_000_000, "ble-adv", centre_hz=2_426_000_000))


def _ble_extra_rows():
    from importlib import import_module

    from airsweeper.listen_metadata import normalise

    read_ble = import_module("airsweeper.listen_ble").read

    def read(ad):
        iq, frame = _ble_frame(38, ad)
        [(_, check, row)] = read_ble(iq, 4_000_000, "ble-adv", centre_hz=2_426_000_000)
        assert check == "BLE CRC-24" and row["frame_hex"] == frame.hex()
        normalise(row, "ble-adv", "messages")
        return row

    rows = {}
    rows["bthome"] = read(_ad_element(0x16, b"\xd2\xfc\x40\x02\x29\x09\x03\x2e\x16"))
    rows["mibeacon"] = read(
        _ad_element(
            0x16,
            b"\x95\xfe\x40\x20\x34\x12\x05\x0d\x10\x04\xea\x00\x37\x02",
        )
    )
    rows["atc"] = read(
        _ad_element(
            0x16,
            b"\x1a\x18"
            + bytes([6, 5, 4, 3, 2, 1])
            + (2345).to_bytes(2, "little")
            + (5678).to_bytes(2, "little")
            + (3050).to_bytes(2, "little")
            + bytes([87, 9, 1]),
        )
    )
    rows["switchbot"] = read(
        _ad_element(0x16, b"\x3d\xfd" + bytes([ord("T"), 0, 87, 4, 0x80 | 23, 56]))
    )
    rows["eddystone"] = read(_ad_element(0x16, b"\xaa\xfe\x10\xeb\x01test\x00"))
    rows["ruuvi"] = read(_ruuvi_format5_ad(bytes([1, 2, 3, 4, 5, 6])))
    rows["govee"] = read(_ad_element(0xFF, b"\x88\xec\x00\x03\xde\xa1\x57\x00"))
    rows["inkbird"] = read(
        _ad_element(0x09, b"sps")
        + _ad_element(
            0xFF,
            (2345).to_bytes(2, "little") + (5678).to_bytes(2, "little") + b"\x00\x00\x00\x57\x00",
        )
    )
    rows["thermopro"] = read(
        _ad_element(0x09, b"TP357") + _ad_element(0xFF, b"\xc2\xea\x00\x38\x02\x00")
    )
    rows["ibeacon"] = read(
        _ad_element(
            0xFF,
            b"\x4c\x00\x02\x15"
            + UUID("12345678-1234-5678-1234-567812345678").bytes
            + bytes([0, 1, 0, 2, 0xC5]),
        )
    )
    return rows


def test_ble_sensor_and_beacon_decodes():
    rows = _ble_extra_rows()
    assert (rows["bthome"]["temperature_C"], rows["bthome"]["humidity"]) == (23.45, 56.78)
    assert rows["bthome"]["service_uuids"] == ["fcd2"]
    assert (rows["mibeacon"]["temperature_C"], rows["mibeacon"]["humidity"]) == (23.4, 56.7)
    assert rows["mibeacon"]["product_id"] == 0x1234
    assert rows["atc"]["mac"] == "01:02:03:04:05:06"
    assert rows["atc"]["temperature_C"] == 23.45 and rows["atc"]["voltage_V"] == 3.05
    assert rows["switchbot"]["temperature_C"] == 23.4
    assert rows["eddystone"]["url"] == "https://www.test.com/"
    assert rows["ruuvi"]["mac"] == "01:02:03:04:05:06"
    assert rows["ruuvi"]["temperature_C"] == 11.75
    assert rows["ruuvi"]["pressure_hPa"] == 1013.25
    assert (rows["govee"]["temperature_C"], rows["govee"]["humidity"]) == (25.3, 60.1)
    assert (rows["inkbird"]["temperature_C"], rows["inkbird"]["humidity"]) == (23.45, 56.78)
    assert (rows["thermopro"]["temperature_C"], rows["thermopro"]["humidity"]) == (23.4, 56)
    assert rows["thermopro"]["battery_pct"] == 100
    assert rows["ibeacon"]["ibeacon_uuid"] == "12345678-1234-5678-1234-567812345678"
    assert (rows["ibeacon"]["major"], rows["ibeacon"]["minor"]) == (1, 2)


def test_ble_bthome_channel_keeps_rf_channel():
    from airsweeper.listen_metadata import normalise

    read = import_module("airsweeper.listen_ble").read
    ad = _ad_element(0x16, b"\xd2\xfc\x40\x60\x03")
    iq, frame = _ble_frame(38, ad)
    [(_, check, row)] = read(iq, 4_000_000, "ble-adv", centre_hz=2_426_000_000)
    assert check == "BLE CRC-24" and row["frame_hex"] == frame.hex()
    assert row["channel"] == 38
    assert row["bthome_channel"] == 3
    stored = normalise(row, "ble-adv", "messages")
    assert stored["channel"] == 38 and stored["bthome_channel"] == 3


def test_ble_short_thermopro_manufacturer_body_does_not_abort_reader():
    read = import_module("airsweeper.listen_ble").read
    short = _ad_element(0x09, b"TP357") + _ad_element(0xFF, b"\x88\xec\x00\xea\x00\x38")
    valid = _ad_element(0x09, b"TP357") + _ad_element(0xFF, b"\xc2\xea\x00\x38\x02\x00")
    short_iq, short_frame = _ble_frame(38, short)
    valid_iq, _ = _ble_frame(38, valid)
    iq = np.concatenate([short_iq, valid_iq])
    rows = list(read(iq, 4_000_000, "ble-adv", centre_hz=2_426_000_000))
    assert [check for _, check, _ in rows] == ["BLE CRC-24", "BLE CRC-24"]
    first, second = (row for _, _, row in rows)
    assert first["local_name"] == "TP357" and first["frame_hex"] == short_frame.hex()
    assert "temperature_C" not in first and "humidity" not in first
    assert (second["temperature_C"], second["humidity"]) == (23.4, 56)


@pytest.mark.parametrize(
    ("ad", "encrypted", "outer"),
    [
        (
            b"\x03\x31\x00\x01\x03\x03\x34\x12\x04\x09ENC",
            True,
            {"local_name": "ENC", "service_uuids": ["1234"]},
        ),
        (
            _ad_element(0x16, b"\xd2\xfc\x41\x00\x01\x02\x03"),
            True,
            {"service_uuids": ["fcd2"]},
        ),
        (
            _ad_element(0x16, b"\xd2\xfc\x40\x02\x29\x09\x03\x2e\x16"),
            False,
            {"service_uuids": ["fcd2"]},
        ),
    ],
    ids=["ead", "encrypted-bthome", "clear-bthome"],
)
def test_ble_withheld_payload_encryption_reaches_store(tmp_path, ad, encrypted, outer):
    from airsweeper import listen_store
    from airsweeper.listen import decode_channel
    from airsweeper.listen.recordings import Cut

    read = import_module("airsweeper.listen_ble").read
    iq, frame = _ble_frame(38, ad)
    iq = iq.astype(np.complex64)
    [(_, check, row)] = read(iq, 4_000_000, "ble-adv", centre_hz=2_426_000_000)
    assert check == "BLE CRC-24"
    for key, value in outer.items():
        assert row[key] == value
    cut = Cut(
        tmp_path / "ble.sigmf-data",
        datetime(2026, 1, 1, tzinfo=UTC),
        4_000_000,
        2_426_000_000,
        1_000_000,
        "ci16_le",
        1.0,
        0,
        iq.size,
        (),
        "synthetic",
    )
    batch = decode_channel(cut, 2_426_000_000, iq, "ble-adv", work=tmp_path)
    assert len(batch.messages) == 1
    with listen_store.run(tmp_path / "listen.db", {}) as store:
        listen_store.save_batch(store, tmp_path, cut.recording(), "ble", vars(batch))
        db, _ = store
        [(stored_encrypted, raw, text, passed, check_kind, fields_json)] = db.execute(
            "SELECT encrypted, raw, text, passed, check_kind, fields FROM messages"
        ).fetchall()
    decoded = json.loads(fields_json)["decoded"]
    assert (stored_encrypted, passed, check_kind, text) == (int(encrypted), 1, "BLE CRC-24", None)
    assert (row.get("encrypted") is True) if encrypted else ("encrypted" not in row)
    for key, value in outer.items():
        assert decoded[key] == value
    if encrypted:
        assert raw is None
        assert decoded.get("encrypted") is True
        assert "frame_hex" not in decoded
    else:
        assert raw == frame
        assert decoded["frame_hex"] == frame.hex()
        assert "encrypted" not in decoded


def test_ble_withheld_payload_keeps_clear_outer_fields_in_harvest(tmp_path):
    from airsweeper.harvest import decode, parse
    from airsweeper.synth.scene import write_scene

    ad = b"\x03\x31\x00\x01\x03\x03\x34\x12\x04\x09ENC"
    iq, _ = _ble_frame(38, ad)
    rate, hz = 4_000_000, 2_426_000_000
    iq = np.pad(iq, (rate // 25, rate // 10)).astype(np.complex64)
    folder = tmp_path / "recordings"
    meta = write_scene(folder, "ble", iq, hz, rate)
    requests = parse([f"{hz}:1000000:packet-ble-adv"])
    work = decode.Work(folder / "ble.sigmf-meta", meta, requests, 0, False, tmp_path, True)
    rows, errors, _, _ = decode.scan(work, None)
    assert not errors
    [result] = rows.values()
    [(_, event)] = [item for item in result.output if item[0] == "messages"]
    decoded = event["decoded"]
    assert decoded["encrypted"] is True
    assert decoded["local_name"] == "ENC" and decoded["service_uuids"] == ["1234"]
    assert "frame_hex" not in decoded


def test_ble_harvest_keeps_decoded_certainty_and_good_frames_across_windows(tmp_path):
    from unittest.mock import patch

    from airsweeper import telemetry
    from airsweeper.harvest import decode, parse
    from airsweeper.model import Certainty
    from airsweeper.synth.scene import write_scene

    rate, hz = 4_000_000, 2_426_000_000
    clear_iq, _ = _ble_frame(38, b"\x03\x09QA")
    encrypted_iq, _ = _ble_frame(38, b"\x03\x31\x00\x01\x03\x03\x34\x12\x04\x09ENC")
    iq = np.zeros(round(4.5 * rate), dtype=np.complex64)
    for at_s, wave in ((0.5, clear_iq), (2.5, encrypted_iq)):
        at = round(at_s * rate)
        iq[at : at + len(wave)] += wave.astype(np.complex64)
    folder = tmp_path / "recordings"
    meta = write_scene(folder, "ble-windows", iq, hz, rate)
    requests = parse([f"{hz}:1000000:packet-ble-adv"])
    work = decode.Work(
        folder / "ble-windows.sigmf-meta", meta, requests, 0, False, tmp_path, False
    )
    with patch.object(telemetry, "start") as start:
        rows, errors, _, _ = decode.scan(work, None)
    assert not errors
    [result] = rows.values()
    assert result.frames == 2
    assert result.certainty == Certainty.DECODED
    assert start.return_value.stage.call_args.kwargs["passed"] == 1


def test_ble_ead_and_clear_bthome_text_reaches_listen_store(tmp_path):
    ad = b"\x03\x31\x00\x01" + _ad_element(0x16, b"\xd2\xfc\x40\x53\x02OK")
    read = import_module("airsweeper.listen_ble").read
    iq, _ = _ble_frame(38, ad)
    [(_, check, row)] = read(iq, 4_000_000, "ble-adv", centre_hz=2_426_000_000)
    assert check == "BLE CRC-24"
    assert row["text"] == "OK" and "frame_hex" not in row
    stored, _ = _ble_store_rows(tmp_path, ad, "ead_text")
    [(encrypted, raw, text, fields_json)] = stored
    decoded = json.loads(fields_json)["decoded"]
    assert (encrypted, raw, text) == (0, None, "OK")
    assert decoded["text"] == "OK" and "frame_hex" not in decoded
    assert "encrypted" not in decoded
    assert row.get("encrypted") is not True


def test_ble_ead_and_clear_bthome_text_survives_harvest(tmp_path):
    ad = b"\x03\x31\x00\x01" + _ad_element(0x16, b"\xd2\xfc\x40\x53\x02OK")
    [event] = _ble_harvest_messages(tmp_path, ad, "ead_text")
    decoded = event["decoded"]
    assert decoded.get("text") == "OK"
    assert "frame_hex" not in decoded
    assert decoded.get("encrypted") is not True


def test_ble_ruuvi_format5_mac_is_msb_first(tmp_path):
    read = import_module("airsweeper.listen_ble").read
    ad = _ruuvi_format5_ad(bytes(range(0x12, 0x18)))
    iq, frame = _ble_frame(38, ad)
    [(_, check, row)] = read(iq, 4_000_000, "ble-adv", centre_hz=2_426_000_000)
    assert check == "BLE CRC-24"
    assert row["mac"] == "12:13:14:15:16:17"
    assert row["adva"] == "17:16:15:14:13:12"
    assert {"scheme": "ble-addr", "role": "sender", "value": "17:16:15:14:13:12"} in row["parties"]
    assert {"scheme": "ble-addr", "role": "device", "value": "12:13:14:15:16:17"} in row["parties"]
    stored, _ = _ble_store_rows(tmp_path, ad, "ruuvi")
    [(encrypted, raw, text, fields_json)] = stored
    decoded = json.loads(fields_json)["decoded"]
    assert (encrypted, raw, text) == (0, frame, None)
    assert decoded["mac"] == "12:13:14:15:16:17"
    assert {
        "scheme": "ble-addr",
        "role": "device",
        "value": "12:13:14:15:16:17",
    } in decoded["parties"]


def test_ble_eddystone_eid_identifier_offset(tmp_path):
    read = import_module("airsweeper.listen_ble").read
    frame_data = bytes.fromhex("30ee1020304050607080")
    ad = _ad_element(0x16, b"\xaa\xfe" + frame_data)
    iq, frame = _ble_frame(38, ad)
    [(_, check, row)] = read(iq, 4_000_000, "ble-adv", centre_hz=2_426_000_000)
    assert check == "BLE CRC-24"
    assert row["eddystone_type"] == "eid"
    assert row["eid"] == "1020304050607080"
    short_iq, _ = _ble_frame(38, _ad_element(0x16, b"\xaa\xfe" + frame_data[:9]))
    [(_, _, short_row)] = read(short_iq, 4_000_000, "ble-adv", centre_hz=2_426_000_000)
    assert "eddystone_type" not in short_row and "eid" not in short_row
    stored, _ = _ble_store_rows(tmp_path, ad, "eid")
    [(encrypted, raw, text, fields_json)] = stored
    decoded = json.loads(fields_json)["decoded"]
    assert (encrypted, raw, text) == (0, frame, None)
    assert decoded["eid"] == "1020304050607080"


def test_ble_extended_advertisement_keeps_clear_fields():
    from importlib import import_module

    from airsweeper.listen_metadata import normalise

    read_ble = import_module("airsweeper.listen_ble").read
    adva = bytes(range(18, 24))
    ad = _ad_element(0x09, b"EXT") + _ad_element(0x16, b"\xd2\xfc\x40\x02\x29\x09")
    header = bytes([0x01 | 0x08 | 0x40]) + adva + b"\x34\x12" + b"\xee"
    payload = bytes([len(header)]) + header + ad
    iq, frame = _ble_payload_frame(38, payload, kind=7)
    [(_, check, row)] = read_ble(iq, 4_000_000, "ble-adv", centre_hz=2_426_000_000)
    assert check == "BLE CRC-24"
    assert row["pdu_type"] == "ADV_EXT_IND"
    assert row["adva"] == "17:16:15:14:13:12"
    assert row["local_name"] == "EXT" and row["temperature_C"] == 23.45
    assert (row["adi"], row["did"], row["sid"]) == (0x1234, 0x234, 1)
    assert row["tx_power_dbm"] == -18
    assert row["frame_hex"] == frame.hex()
    normalise(row, "ble-adv", "messages")


# IEEE 802.15.4-2006 table 24, in c0-first order (each row is a PHY symbol).
_CHIPS = (
    0xD9C3522E,
    0xED9C3522,
    0x2ED9C352,
    0x22ED9C35,
    0x522ED9C3,
    0x3522ED9C,
    0xC3522ED9,
    0x9C3522ED,
    0x8C96077B,
    0xB8C96077,
    0x7B8C9607,
    0x77B8C960,
    0x077B8C96,
    0x6077B8C9,
    0x96077B8C,
    0xC96077B8,
)


def _wp_frame(control, fields, *, corrupt=False):
    mac = control.to_bytes(2, "little") + fields
    data = np.unpackbits(np.frombuffer(mac, np.uint8), bitorder="little")
    crc = _remainder(int("".join(map(str, data)), 2) << 16, 0x11021)
    frame = mac + np.packbits(_bits(crc, 16), bitorder="little").tobytes()
    octets = bytes([len(frame)]) + frame
    if corrupt:
        octets = octets[:-1] + bytes([octets[-1] ^ 1])
    nibbles = [0] * 8 + [7, 10] + [n for b in octets for n in (b & 15, b >> 4)]
    chips = np.array([b for s in nibbles for b in _bits(_CHIPS[s], 32)])
    pulses = np.zeros(len(chips) * 2, dtype=np.complex64)
    pulses[::4] = 2 * chips[::2] - 1
    pulses[2::4] = 1j * (2 * chips[1::2] - 1)
    iq = np.pad(np.convolve(pulses, np.sin(np.pi * np.arange(4) / 4)), (211, 1024))
    return iq * np.exp(2j * np.pi * 55_000 / 4_000_000 * np.arange(iq.size)), frame


def _aps_ccm_encrypt(key, nonce, aad, plain, mic_len=4):
    from airsweeper.lora_body import _aes128_encrypt_block as aes_block

    padded = plain + bytes(-len(plain) % 16)
    ct = bytearray()
    for index, offset in enumerate(range(0, len(padded), 16), 1):
        stream = aes_block(key, bytes([1]) + nonce + index.to_bytes(2, "big"))
        ct.extend(a ^ b for a, b in zip(padded[offset : offset + 16], stream, strict=True))
    ct = bytes(ct[: len(plain)])
    if not mic_len:
        return ct
    s0 = aes_block(key, bytes([1]) + nonce + bytes(2))
    flags = 0x40 | (((mic_len - 2) // 2) << 3) | 1
    x = aes_block(key, bytes([flags]) + nonce + len(plain).to_bytes(2, "big"))

    def mac(block):
        nonlocal x
        x = aes_block(key, bytes(a ^ b for a, b in zip(x, block, strict=True)))

    auth = len(aad).to_bytes(2, "big") + aad
    auth += bytes(-len(auth) % 16)
    for offset in range(0, len(auth), 16):
        mac(auth[offset : offset + 16])
    for offset in range(0, len(padded), 16):
        mac(padded[offset : offset + 16])
    return ct + bytes(a ^ b for a, b in zip(x[:mic_len], s0[:mic_len], strict=True))


@pytest.mark.parametrize("mode", [2, 3])
def test_802154_public_beacon(mode):
    read = import_module("airsweeper.listen_802154").read
    addr = bytes(range(18, 20 if mode == 2 else 26))
    control = (mode << 14) | 0x1000
    iq, frame = _wp_frame(control, b"\x2a\xcd\xab" + addr + b"\xff\x4f\x00\x00")
    [(delay, check, row)] = read(iq, 4_000_000, "ieee802154")
    assert delay == pytest.approx(211 / 4_000_000, abs=1e-6)
    assert check == "IEEE 802.15.4 FCS"
    expected_addr = addr[::-1].hex()
    expected_party = (
        {"scheme": "802.15.4-short", "role": "sender", "value": f"abcd/{expected_addr}"}
        if mode == 2
        else {"scheme": "eui64", "role": "sender", "value": expected_addr}
    )
    assert row["certainty"] == "decoded"
    assert row["mac"]["frame_control"] == control
    assert row["mac"]["frame_type"] == "beacon"
    assert row["mac"]["sequence"] == 42
    assert row["mac"]["source_pan"] == "abcd"
    assert row["mac"]["source"] == expected_addr
    assert row["parties"] == [expected_party]
    assert row["frame_hex"] == frame.hex()


def test_802154_clear_data_and_secured_header_only():
    read = import_module("airsweeper.listen_802154").read
    # Clear data frame (version 1, PAN compressed, short dest + EUI-64 src).
    dst_short = b"\x34\x12"
    src_eui64 = bytes(range(1, 9))
    control = 0xD841  # data, PAN compression, dst=short(2), src=eui64(3), version=1
    iq, frame = _wp_frame(control, b"\x07\xcd\xab" + dst_short + src_eui64 + b"\xde\xad")
    [(_, check, row)] = read(iq, 4_000_000, "ieee802154")
    assert check == "IEEE 802.15.4 FCS"
    assert row["certainty"] == "decoded"
    assert row["mac"]["frame_type"] == "data"
    assert row["mac"]["sequence"] == 7
    assert row["mac"]["destination_pan"] == "abcd"
    assert row["parties"] == [
        {"scheme": "802.15.4-short", "role": "receiver", "value": "abcd/1234"},
        {"scheme": "eui64", "role": "sender", "value": src_eui64[::-1].hex()},
    ]
    assert row["frame_hex"] == frame.hex()

    # Secured data frame (security bit 0x0008 set, ENC-MIC-32): keep clear header
    # and parties, leave encrypted payload unread and out of frame_hex.
    sec_control = 0x9849  # data, security=1, PAN compression, dst=short, src=short, version=1
    sec_header = b"\x11\xcd\xab\x78\x56\x34\x12" + b"\x0d\x01\x02\x03\x04\x03"
    secret = b"SECRET!!"
    mic = b"\xaa\xbb\xcc\xdd"
    iq_sec, _ = _wp_frame(sec_control, sec_header + secret + mic)
    [(_, _, sec_row)] = read(iq_sec, 4_000_000, "ieee802154")
    assert sec_row["certainty"] == "measured"
    assert sec_row["mac"]["frame_type"] == "data"
    assert sec_row["mac"]["sequence"] == 0x11
    assert sec_row["mac"]["destination_pan"] == "abcd"
    assert sec_row["mac"]["security_level"] == 5
    assert sec_row["mac"]["frame_counter"] == 0x04030201
    assert sec_row["parties"] == [
        {"scheme": "802.15.4-short", "role": "receiver", "value": "abcd/5678"},
        {"scheme": "802.15.4-short", "role": "sender", "value": "abcd/1234"},
    ]
    assert "frame_hex" not in sec_row
    assert sec_row["header_hex"] == (sec_control.to_bytes(2, "little") + sec_header).hex()
    assert secret.hex() not in repr(sec_row) and "SECRET" not in repr(sec_row)

    # Clear legacy immediate ACK: no addresses, no parties key, full frame_hex kept.
    iq_ack, ack_frame = _wp_frame(0x0002, b"\x55")
    [(_, _, ack_row)] = read(iq_ack, 4_000_000, "ieee802154")
    assert ack_row["certainty"] == "decoded"
    assert ack_row["mac"]["frame_type"] == "ack"
    assert ack_row["mac"]["sequence"] == 0x55
    assert "parties" not in ack_row
    assert ack_row["frame_hex"] == ack_frame.hex()


def test_802154_rejects_malformed_and_bad_fcs():
    read = import_module("airsweeper.listen_802154").read
    fields = b"\x2a\xcd\xab\x12\x13\xff\x4f\x00\x00"
    for control, body, damaged in (
        (0x9000, fields, True),  # damaged FCS
        (0x9008, fields, False),  # invalid reserved bits in aux security header (0xff)
        (0x8008, fields, False),  # version 0 with security bit set (no aux header)
        (0x9004, fields, False),  # reserved frame type 4
        (0xB000, fields, False),  # reserved version 3
        (0x4000, fields, False),  # reserved source address mode 1
    ):
        iq, _ = _wp_frame(control, body, corrupt=damaged)
        assert not list(read(iq, 4_000_000, "ieee802154"))
    iq, _ = _wp_frame(0x9000, fields)
    assert not list(read(iq[:-1300], 4_000_000, "ieee802154"))


def _dect_burst(header, tail, *, corrupt=False, extended=False):
    body = header << 40 | tail
    check = _remainder(body << 16, 0x10589) ^ 1
    bits = _bits(0xAAAAE98A, 32) + _bits(body, 48) + _bits(check ^ corrupt, 16)
    if extended:
        bits.extend([0, 1] * 160)
    return gfsk(np.array(bits, np.uint8), 4, 4_608_000, 288_000, 0.5)


def _dect_train(headers, *, corrupt=False, extended=False):
    samples = np.zeros(4_608_000 // 25, np.complex64)
    for i, (header, tail) in enumerate(headers):
        wave = _dect_burst(header, tail, corrupt=corrupt, extended=extended)
        start = 201 + i * 46_080
        samples[start : start + wave.size] = wave
    return samples


def _dect_active_train(header, tail, total_bits):
    body = header << 40 | tail
    check = _remainder(body << 16, 0x10589) ^ 1
    bits = _bits(0xAAAAE98A, 32) + _bits(body, 48) + _bits(check, 16)
    bits += [0, 1] * ((total_bits - 96) // 2)
    wave = gfsk(np.array(bits[:total_bits], np.uint8), 4, 4_608_000, 288_000, 0.5)
    samples = np.zeros(4_608_000 // 25, np.complex64)
    for i in range(3):
        start = 201 + i * 46_080
        samples[start : start + wave.size] = wave
    return samples


def test_dect_fixed_part_a_field_only():
    read = import_module("airsweeper.listen_dect").read
    emc, fpn, rpn = 0xFEDC, 0x1FFAA, 3
    pari = emc << 17 | fpn
    rfpi = 1 << 39 | pari << 3 | rpn
    headers = [(0x6E, rfpi), (0x8E, 3 << 36 | 1 << 30 | 0x1234), (0x8E, 0x6F0F345678)]
    rows = list(read(_dect_train(headers), 4_608_000, "dect"))
    assert len(rows) == 3 and all(check == "DECT A-field R-CRC" for _, check, _ in rows)
    identity, capabilities, timing = (row for _, _, row in rows)
    assert identity["certainty"] == "decoded"
    assert identity["ari_class"] == "A"
    assert identity["rfpi"] == f"{rfpi:010x}"
    assert identity["pari"] == f"{pari:09x}"
    assert identity["emc"] == emc
    assert identity["fpn"] == fpn
    assert identity["rpn"] == rpn
    assert identity["sari_available"] is True
    assert identity["parties"] == [
        {"scheme": "dect-rfpi", "role": "sender", "value": f"{rfpi:010x}"}
    ]
    assert len(identity["frame_hex"]) == 16
    assert capabilities["certainty"] == "decoded"
    assert capabilities["physical_mac_capabilities"] == 1 << 14
    assert capabilities["higher_layer_capabilities"] == 0x1234
    assert len(capabilities["frame_hex"]) == 16
    assert timing["certainty"] == "decoded"
    assert timing["multiframe_number"] == 0x345678
    assert len(timing["frame_hex"]) == 16


def test_dect_class_b_and_single_crc_measured():
    read = import_module("airsweeper.listen_dect").read
    # Class B: E=0, ARC=1, EIC=0x1234, FPN=0x56, FPS=0x7, RPN=0x89
    pari_b = (1 << 28) | (0x1234 << 12) | (0x56 << 4) | 0x7
    rfpi_b = (pari_b << 8) | 0x89
    rows = list(read(_dect_train([(0x6E, rfpi_b)] * 3), 4_608_000, "dect"))
    assert len(rows) == 3
    row = rows[0][2]
    assert row["certainty"] == "decoded"
    assert row["ari_class"] == "B"
    assert row["rfpi"] == f"{rfpi_b:010x}"
    assert row["pari"] == f"{pari_b:08x}"
    assert row["eic"] == 0x1234
    assert row["fpn"] == 0x56
    assert row["fps"] == 0x7
    assert row["rpn"] == 0x89
    assert row["parties"] == [{"scheme": "dect-rfpi", "role": "sender", "value": f"{rfpi_b:010x}"}]

    # Class C: E=1, ARC=2, POC=0x2345, FPN=0x67, FPS=0x8, RPN=0x9A
    pari_c = (2 << 28) | (0x2345 << 12) | (0x67 << 4) | 0x8
    rfpi_c = (1 << 39) | (pari_c << 8) | 0x9A
    rows_c = list(read(_dect_train([(0x6E, rfpi_c)] * 3), 4_608_000, "dect"))
    assert len(rows_c) == 3 and rows_c[0][2]["ari_class"] == "C"
    assert all(row["certainty"] == "decoded" for _, _, row in rows_c)
    assert rows_c[0][2]["poc"] == 0x2345 and rows_c[0][2]["fpn"] == 0x67
    assert rows_c[0][2]["pari"] == f"{pari_c:08x}" and rows_c[0][2]["rfpi"] == f"{rfpi_c:010x}"

    # A single checked R-CRC pass still promotes once the recording-level bound holds.
    samples = np.zeros(4_608_000 // 25, np.complex64)
    for i, bad in enumerate((False, True, True)):
        wave = _dect_burst(0x6E, rfpi_b, corrupt=bad)
        start = 201 + i * 46_080
        samples[start : start + wave.size] = wave
    single = list(read(samples, 4_608_000, "dect"))
    assert len(single) == 1
    assert single[0][2]["certainty"] == "decoded"


def test_dect_rejects_nonbroadcast_and_bad_crc():
    read = import_module("airsweeper.listen_dect").read
    headers = [(0x6E, 0xAB00000003)] * 3
    for iq in (
        _dect_train(headers, corrupt=True),
        _dect_train(headers, extended=True),
        _dect_train([(0xEE, 0xAB00000003)] * 3),
        _dect_train([(0x60, 0xAB00000003)] * 3),
        _dect_train(headers[:2]),
    ):
        assert not list(read(iq, 4_608_000, "dect"))


@pytest.mark.parametrize("first_frame", [0, 8])
def test_dect_keeps_interleaved_short_slots(first_frame):
    read = import_module("airsweeper.listen_dect").read
    rate, frame = 4_608_000, 46_080
    # Two valid three-frame runs in different slots. The second placement
    # crosses the 100 ms scan seam with its last frame on the far side.
    start = first_frame * frame
    expected = [
        (start + n * frame + slot + drift * n, value + n)
        for n in range(3)
        for slot, drift, value in [(203, 2, 1000), (2 * 1920 + 209, -2, 2000)]
    ]
    rng = np.random.default_rng(11)
    noise = rng.normal(size=(2, (first_frame + 4) * frame))
    iq = (0.015 * (noise[0] + 1j * noise[1])).astype(np.complex64)
    # Checked packets without a third consecutive frame must not borrow the
    # timing proof from either of the established slots.
    unproved = [(start + n * frame + 6 * 1920 + 211, 9000 + n) for n in (0, 1)]
    for at, value in expected + unproved:
        wave = _dect_burst(0x8E, 0x6F0F000000 | value)
        iq[at : at + len(wave)] += wave
    rows = list(read(iq, rate, "dect"))
    assert [(row["certainty"], row["multiframe_number"]) for _, _, row in rows] == [
        ("decoded", value) for _, value in expected
    ], "Interleaved DECT slots must each be reported once in sample order"
    assert all(check == "DECT A-field R-CRC" for _, check, _ in rows)
    assert [delay * rate for delay, _, _ in rows] == pytest.approx(
        [at for at, _ in expected], abs=4
    )


def test_dect_active_p32_p08_and_class_e_headers():
    from airsweeper.listen_metadata import normalise

    read = import_module("airsweeper.listen_dect").read

    def read_one(header, tail, total_bits):
        rows = list(read(_dect_active_train(header, tail, total_bits), 4_608_000, "dect"))
        assert len(rows) == 3
        for _, check, row in rows:
            assert check == "DECT A-field R-CRC" and len(row["frame_hex"]) == 16
            normalise(row, "dect", "messages")
        return rows[0][2]

    # QT type 0: static system information on P32.
    tail = (0 << 36) | (0x05 << 32) | (0x02 << 24) | (0x00 << 16) | (0x05 << 8) | 0x06
    row = read_one(0x8E, tail, 424)
    assert row["qt_type"] == 0 and row["slot_number"] == 5
    assert row["carrier_number"] == 5 and row["scan_carrier_number"] == 6
    assert 0 in row["carriers_available"]

    # QT type 4: extended fixed part capabilities on P08.
    a8 = (1 << 2) | (1 << 1)
    a9 = 0x80 | 0x20 | 0x04 | 0x02
    tail = (4 << 36) | (a8 << 32) | (a9 << 24) | (0x12 << 16) | (0x34 << 8) | 0x56
    row = read_one(0x8E, tail, 200)
    assert row["qt_type"] == 4
    assert row["crfp_hops"] == 1 and row["crfp_encryption"] is True
    assert row["rep_hops"] == 1 and row["sync"] == 2
    assert row["mac_suspend"] is True and row["mac_ipq"] is True
    assert row["higher_layer_capabilities"] == 0x123456

    # QT type 6: multiframe number on P32.
    tail = (6 << 36) | (0x00 << 32) | (0x00 << 24) | (0x12 << 16) | (0x34 << 8) | 0x56
    row = read_one(0x8E, tail, 424)
    assert row["qt_type"] == 6 and row["multiframe_number"] == 0x123456

    # Class E NT identity on P08.
    tail = (1 << 39) | (4 << 36) | (0x1234 << 20) | (0xABC << 8) | 0x5D
    row = read_one(0x6E, tail, 200)
    assert row["ari_class"] == "E" and row["sari_available"] is True
    assert (row["fil"], row["fpn"], row["rpn"]) == (0x1234, 0xABC, 0x5D)


_ERMES_APT = 0x24E188E4
_ERMES_MD = 0x3579FBBB


def _ermes_encode(word: int) -> int:
    return (word << 12) | _remainder(word << 12, 0x1ACD)


def _ermes_batch(
    errors=0,
    *,
    country=99,
    addresses: list[int] | None = None,
    messages: list[list[int]] | None = None,
    corrupt_msg_word: int | None = None,
    bad_apt: bool = False,
    trailing: bool = True,
):
    # ETS 300 133-4 clauses 5.2, 5.3, 5.4, 5.5, 6.4, 6.5 and 7.2.
    sync = "001000100010001000100010001000100010100010000010100000101010"
    si = (
        (country << 29) | (7 << 26) | (62 << 20) | (1 << 19) | (18 << 13) | (59 << 7) | (4 << 4) | 8
    )
    out = [int(b) for b in sync]
    for i, word in enumerate((si >> 18, si & 0x3FFFF, 3 << 11 | 20 << 6 | 29 << 1)):
        value = _ermes_encode(word)
        if i == 0:
            value ^= (1 << errors) - 1
        out.extend(_bits(value, 30))
    if addresses is None and messages is None:
        out.extend([0, 1, 1, 0] * 22)  # short SI-only capture
    else:
        addrs = list(addresses or [])
        addr_total = 5
        while addr_total <= len(addrs):
            addr_total += 9
        addr_codewords = [_ermes_encode(a) for a in addrs]
        apt_word = _ERMES_APT ^ (0b111 if bad_apt else 0)
        addr_codewords.extend([apt_word] * (addr_total - len(addrs)))
        for cw in addr_codewords:
            out.extend(_bits(cw, 30))
        msg_codewords: list[int] = []
        if messages is not None:
            for msg in messages:
                msg_codewords.append(_ERMES_MD)
                msg_codewords.extend(_ermes_encode(w) for w in msg)
            if trailing:
                msg_codewords.append(_ERMES_MD)
        while len(msg_codewords) % 9:
            msg_codewords.append(_ERMES_MD if trailing else _ermes_encode(0x2A555))
        if corrupt_msg_word is not None:
            msg_codewords[corrupt_msg_word] ^= 0b111  # 3 errors: uncorrectable
        if msg_codewords:
            blocks = np.array([_bits(cw, 30) for cw in msg_codewords], dtype=np.uint8).reshape(
                -1, 9, 30
            )
            out.extend(blocks.transpose(0, 2, 1).reshape(-1).tolist())
    pairs = np.array(out).reshape(-1, 2) @ np.array([2, 1])
    hz = np.repeat(np.array([-4687.5, -1562.5, 4687.5, 1562.5])[pairs], 16)
    hz = np.r_[np.zeros(320), hz, np.zeros(320)]
    return np.exp(2j * np.pi / 50_000 * np.cumsum(hz + 300)).astype(np.complex64)


@pytest.mark.parametrize("errors", [0, 2])
def test_ermes_checked_public_system_words(errors):
    read = import_module("airsweeper.listen_ermes").read
    [(delay, check, row)] = read(_ermes_batch(errors), 50_000, "ermes")
    assert delay == pytest.approx(320 / 50_000, abs=0.0002)
    assert check == "ERMES BCH(30,18)"
    assert row["certainty"] == "decoded"
    assert row["country_code"] == 99
    assert row["operator_code"] == 7
    assert row["paging_area"] == 62
    assert row["external_traffic"] is True
    assert row["border_area"] is False
    assert row["frequency_subset"] == 18
    assert row["cycle"] == 59
    assert row["subsequence"] == 4
    assert row["batch"] == 8
    assert row["zone"] == 3
    assert row["corrected_bits"] == errors


def test_ermes_checked_address_and_message_framing():
    read = import_module("airsweeper.listen_ermes").read
    init_addr = 0x12345
    local_addr = (init_addr << 4) | 8
    # 36-bit header: local_address(22) | msg_no(5)=7 | EB(1)=0 | AII(1)=0 | VIF(7): rsvd=0, cat=2(alpha), umi=1, alert=3
    hdr1 = (local_addr << 14) | (7 << 9) | (0 << 8) | (0 << 7) | (2 << 4) | (1 << 3) | 3
    msg1 = [hdr1 >> 18, hdr1 & 0x3FFFF, 0x2A555]
    # Second message with AII=1: AIT=1, AIN=9
    local_addr2 = (0x0BEEF << 4) | 8
    hdr2 = (local_addr2 << 14) | (12 << 9) | (1 << 8) | (1 << 7) | (1 << 4) | 9
    msg2 = [hdr2 >> 18, hdr2 & 0x3FFFF]

    iq = _ermes_batch(1, addresses=[init_addr, 0x0BEEF], messages=[msg1, msg2])
    [(delay, check, row)] = read(iq, 50_000, "ermes")
    assert delay == pytest.approx(320 / 50_000, abs=0.0002)
    assert check == "ERMES BCH(30,18)"
    assert row["certainty"] == "decoded"
    assert row["addresses"] == [init_addr, 0x0BEEF]
    assert row["address_partition_words"] == 5
    assert row["apt_count"] == 3
    assert row["codeblocks"] == 1
    assert row["delimiters"] == 4
    assert len(row["messages"]) == 2
    first, second = row["messages"]
    assert first["local_address"] == local_addr
    assert first["initial_address"] == init_addr
    assert first["batch"] == 8
    assert first["message_number"] == 7
    assert first["external"] is False
    assert first["additional_info"] is False
    assert first["category"] == "alphanumeric"
    assert first["urgent"] is True
    assert first["alert"] == 3
    assert first["codewords"] == 3
    assert first["data_bits"] == 18
    assert first["frame_hex"]
    assert second["local_address"] == local_addr2
    assert second["external"] is True
    assert second["additional_info"] is True
    assert second["ait"] == 1
    assert second["ain"] == 9
    assert second["codewords"] == 2
    assert row["frame_hex"]

    # Damaged message codeword drops only that damaged message, keeping intact ones.
    iq_bad_msg = _ermes_batch(
        0, addresses=[init_addr, 0x0BEEF], messages=[msg1, msg2], corrupt_msg_word=1
    )
    [(_, _, row_bad)] = read(iq_bad_msg, 50_000, "ermes")
    assert row_bad["certainty"] == "decoded"
    assert [m["local_address"] for m in row_bad["messages"]] == [local_addr2]

    # A damaged APT leaves only measured system information, with no addresses.
    iq_bad_apt = _ermes_batch(0, addresses=[init_addr], messages=[msg1], bad_apt=True)
    [(_, _, row_apt)] = read(iq_bad_apt, 50_000, "ermes")
    assert row_apt["certainty"] == "decoded"
    assert "addresses" not in row_apt and "messages" not in row_apt

    # Empty address partition (5 APTs) with a 1-word segment too short for a 36-bit header.
    iq_empty = _ermes_batch(0, addresses=[], messages=[[0x15555]])
    [(_, _, row_empty)] = read(iq_empty, 50_000, "ermes")
    assert row_empty["certainty"] == "decoded"
    assert row_empty["addresses"] == [] and row_empty["apt_count"] == 5
    assert "messages" not in row_empty


def _ermes_text_words(text, category):
    if category == 2:
        bits = "".join(f"{ord(char):07b}" for char in text)
    else:
        table = "0123456789/ U-.%"
        bits = "".join(f"{table.index(char):04b}" for char in text)
    assert len(bits) % 18 == 0
    return [int(bits[i : i + 18], 2) for i in range(0, len(bits), 18)]


def test_ermes_numeric_and_alphanumeric_text_and_parties(tmp_path):
    from airsweeper import listen_metadata, listen_store

    numeric, alpha = 0x12345, 0x0BEEF
    numeric_header = ((numeric << 4) | 8) << 14 | 1 << 9 | 1 << 4  # numeric category, alert 0
    alpha_header = ((alpha << 4) | 8) << 14 | 2 << 9 | 2 << 4
    messages = [
        [numeric_header >> 18, numeric_header & 0x3FFFF, *_ermes_text_words("123456789", 1)],
        [alpha_header >> 18, alpha_header & 0x3FFFF, *_ermes_text_words("INVENTED PAGE TEXT", 2)],
    ]
    iq = _ermes_batch(0, addresses=[numeric, alpha], messages=messages)
    read = import_module("airsweeper.listen_ermes").read
    [(_, check, row)] = read(iq, 50_000, "ermes")
    assert [message["text"] for message in row["messages"]] == [
        "123456789",
        "INVENTED PAGE TEXT",
    ]
    assert row["text"] == "123456789 INVENTED PAGE TEXT"
    checked = listen_metadata.normalise(
        {"decoded": row, "passed": True, "check": check, "mode": "ermes"}, "ermes", "messages"
    )
    assert {(party["scheme"], party["role"], party["value"]) for party in checked["parties"]} == {
        ("ermes", "receiver", str(numeric)),
        ("ermes", "receiver", str(alpha)),
    }
    with listen_store.run(tmp_path / "listen.db", {}) as (db, run), db:
        listen_store.insert(
            db,
            run,
            tmp_path,
            [
                (
                    "messages",
                    {
                        "mode": "ermes",
                        "decoder": "listen_ermes",
                        "decoder_version": 4,
                        "utc": "2026-01-01T00:00:00Z",
                        "frequency_hz": 433_000_000,
                        "sample_offset": 0,
                        "passed": True,
                        "check": check,
                        "decoded": row,
                    },
                )
            ],
            {"path": "invented", "uid": "invented"},
        )
        text, fields = db.execute("SELECT text,fields FROM messages").fetchone()
    assert text == "123456789 INVENTED PAGE TEXT"
    stored = json.loads(fields)
    assert stored["decoded"]["text"] == text
    assert {(party["role"], party["value"]) for party in stored["parties"]} == {
        ("receiver", str(numeric)),
        ("receiver", str(alpha)),
    }


@pytest.mark.parametrize(
    ("word", "keeps_addresses"), [(5, False), (12, True)], ids=["address", "message"]
)
def test_ermes_isolated_fades_keep_checked_partitions(word, keeps_addresses):
    read = import_module("airsweeper.listen_ermes").read
    iq, rate, _, _, _ = clear_broadcast_iq("ermes")
    # This waveform has 320 lead-in samples, 16 samples per symbol and 15 symbols per word.
    at = 320 + (word * 15 + 3) * 16

    quiet = iq.copy()
    quiet[at : at + 16] *= 0.01  # Sustained low power even though the phase is intact.
    silent_tail = iq.copy()
    silent_tail[at:] = 0
    for stopped in (quiet, silent_tail, iq[:at]):
        [(_, check, row)] = read(stopped, rate, "ermes")
        assert (check, row["certainty"]) == ("ERMES BCH(30,18)", "decoded")
        assert row.get("addresses") == ([0x12345] if keeps_addresses else None)
        assert "messages" not in row

    iq[at] *= 0.01  # A single-sample dip must not discard intact phase data.
    [(_, check, row)] = read(iq, rate, "ermes")
    assert (check, row["certainty"]) == ("ERMES BCH(30,18)", "decoded")
    headers = [(msg["local_address"], msg["message_number"]) for msg in row.get("messages", [])]
    assert (row.get("addresses"), headers) == ([0x12345], [(0x123458, 3)]), (
        "isolated ERMES fade discarded checked partition fields"
    )


def test_ermes_rejects_uncorrectable_invalid_or_short_system_words():
    read = import_module("airsweeper.listen_ermes").read
    for iq in (_ermes_batch(3), _ermes_batch(country=127), _ermes_batch()[:1280]):
        assert not list(read(iq, 50_000, "ermes"))


def clear_broadcast_iq(mode):
    """An invented broadcast with expected count and the receiver tuning."""
    if mode == "ble-adv":
        iq, _ = _ble_frame(38, b"\x05\xff\xff\xff\x2a\x4a\x03\x09QA")
        return iq, 4_000_000, 2_426_000_000, 1_000_000, 1
    if mode == "ieee802154":
        iq, _ = _wp_frame(0x9000, b"\x2a\xcd\xab\x12\x13\xff\x4f\x00\x00")
        return iq, 4_000_000, 2_405_000_000, 2_000_000, 1
    if mode == "dect":
        iq = _dect_train([(0x6E, 0x8FDDB0308A), (0x8E, 0x3040001234), (0x8E, 0x6F0F345678)])
        return iq, 4_608_000, 1_897_344_000, 1_728_000, 3
    if mode == "ermes":
        hdr = (((0x12345 << 4) | 8) << 14) | (3 << 9) | (1 << 4) | 2
        return (
            _ermes_batch(1, addresses=[0x12345], messages=[[hdr >> 18, hdr & 0x3FFFF]]),
            50_000,
            169_412_500,
            13_000,
            1,
        )
    raise ValueError("no clear broadcast fixture for this mode")


@pytest.mark.parametrize(
    ("family", "mode", "rate", "context"),
    [
        ("ble", "ble-adv", 4_000_000, {"centre_hz": 2_402_000_000}),
        ("802154", "ieee802154", 4_000_000, {}),
        ("dect", "dect", 4_608_000, {}),
        ("ermes", "ermes", 50_000, {}),
    ],
)
def test_noise_yields_no_records(family, mode, rate, context):
    mod = import_module(f"airsweeper.listen_{family}")
    # A small noise control checks rejection, not a recording-level probability bound.
    for seed in range(6):
        rng = np.random.default_rng(seed)
        iq = (rng.normal(size=(2, rate // 10)) * [1 if seed % 2 else 0.5]).astype(np.float32)
        assert not list(mod.read(iq[0] + 1j * iq[1], rate, mode, **context))


def test_802154_mic_only_frame_hex_beacon_wisun_and_zigbee_aps(tmp_path):
    import sqlite3
    from contextlib import closing

    from airsweeper import listen_802154, listen_store, listen_sun

    # MIC-only MAC security (level 1) keeps clear payload and frame_hex; level 5 does not.
    fields = (
        b"\x37\x34\x12\x78\x56\xcd\xab\x34\x12"
        + bytes([0x01])
        + (0x11223344).to_bytes(4, "little")
        + b"hello"
        + b"\xaa\xbb\xcc\xdd"
    )
    iq, frame = _wp_frame(0x9809, fields)
    [(_, _, mic_row)] = listen_802154.read(iq, 4_000_000, "ieee802154")
    assert mic_row["mac"]["security_level"] == 1
    assert mic_row["frame_hex"] == frame.hex()

    enc_fields = (
        b"\x37\x34\x12\x78\x56\xcd\xab\x34\x12"
        + bytes([0x05])
        + (0x11223344).to_bytes(4, "little")
        + b"cipher"
        + b"\xaa\xbb\xcc\xdd"
    )
    iq_enc, _ = _wp_frame(0x9809, enc_fields)
    [(_, _, enc_row)] = listen_802154.read(iq_enc, 4_000_000, "ieee802154")
    assert enc_row["mac"]["security_level"] == 5 and "frame_hex" not in enc_row

    # Zigbee and Thread beacons share the superframe fields but expose distinct identities.
    addr = b"\x34\x12"
    spec = (0xC000 | 0x000F | 0x0020).to_bytes(2, "little")
    zflags = 2 | (2 << 4) | 0x0400 | (3 << 11) | 0x8000
    zigbee_payload = (
        bytes([0])
        + zflags.to_bytes(2, "little")
        + bytes(range(1, 9))
        + b"\x11\x22\x33"
        + bytes([9])
    )
    zigbee_frame = listen_sun.header(
        (0x9000).to_bytes(2, "little")
        + b"\x2a\xcd\xab"
        + addr
        + spec
        + b"\x00\x00"
        + zigbee_payload
        + b"\x00\x00"
    )
    beacon = zigbee_frame["beacon"]
    assert beacon["protocol"] == "zigbee" and beacon["epid"] == "0807060504030201"
    assert beacon["permit_join"] and beacon["router_capacity"] and beacon["network_depth"] == 3
    thread_payload = (
        bytes([3, 0x29])
        + b"INVENTED".ljust(16, b"\x00")
        + bytes(range(1, 9))
        + bytes([8, 2, 0xAA, 0xBB])
    )
    thread = listen_sun.header(
        (0x9000).to_bytes(2, "little")
        + b"\x2a\xcd\xab"
        + addr
        + spec
        + b"\x00\x00"
        + thread_payload
        + b"\x00\x00"
    )["beacon"]
    assert thread["protocol"] == "thread" and thread["network_name"] == "INVENTED"
    assert thread["joining"] and thread["native"] and thread["epid"] == "0102030405060708"
    assert thread["steering_data"] == "aabb"

    # Wi-SUN payload IEs: NETNAME, PAN, US and BS nested IEs.
    def short(element, body):
        return ((element << 8) | len(body)).to_bytes(2, "little") + body

    def long(element, body):
        return (0x8000 | (element << 11) | len(body)).to_bytes(2, "little") + body

    content = (
        short(5, b"TESTNET")
        + short(4, (100).to_bytes(2, "little") + (5).to_bytes(2, "little") + bytes([3]))
        + long(1, bytes([50, 10, 20, 0]) + bytes([3, 5]) + (10).to_bytes(2, "little"))
        + long(
            2,
            (1000).to_bytes(4, "little")
            + (7).to_bytes(2, "little")
            + bytes([60, 11, 21, 0])
            + bytes([3, 5])
            + (11).to_bytes(2, "little"),
        )
    )
    outer = ((4 << 11) | len(content)).to_bytes(2, "little") + content
    wisun_header = (
        (0xAA01).to_bytes(2, "little")
        + b"\x37\x34\x12\x78\x56\xcd\xab\x34\x12"
        + bytes([0x00, 0x3F])
        + outer
    )
    wisun = listen_sun.header(wisun_header + b"payload" + b"\x00\x00")["wisun"]
    assert wisun["netname"] == "TESTNET" and wisun["pan"]["pan_size"] == 100
    assert wisun["pan"]["routing_cost"] == 5 and wisun["pan"]["use_parent_bsie"]
    assert wisun["us"]["dwell_interval"] == 50 and wisun["us"]["fixed_channel"] == 10
    assert wisun["bs"]["broadcast_interval"] == 1000
    assert wisun["bs"]["broadcast_schedule_id"] == 7

    # Zigbee NWK header and default-key APS Transport-Key decryption.
    default_key = bytes.fromhex("5a6967426565416c6c69616e63653039")

    plain = (
        bytes([5, 1]) + bytes(range(16)) + bytes([9]) + bytes(range(16, 24)) + bytes(range(24, 32))
    )
    src64 = bytes.fromhex("0102030405060708")
    counter = 0x11223344
    sec_ctrl = 0x25
    aps_counter = 7
    aad = bytes([0x21, aps_counter, sec_ctrl]) + counter.to_bytes(4, "little") + src64
    nonce = src64 + counter.to_bytes(4, "little") + bytes([sec_ctrl])
    encrypted = _aps_ccm_encrypt(default_key, nonce, aad, plain)
    aps = bytes([0x21, aps_counter]) + aad[2:] + encrypted
    nwk = (
        (0x0008).to_bytes(2, "little")
        + (0x0000).to_bytes(2, "little")
        + (0x1234).to_bytes(2, "little")
        + bytes([1, 2])
        + aps
    )
    fields = b"\x37\x34\x12\x78\x56\xcd\xab\x34\x12" + nwk
    iq_zb, zb_frame = _wp_frame(0xA801, fields)
    [(_, _, zb_row)] = listen_802154.read(iq_zb, 4_000_000, "ieee802154")
    assert zb_row["nwk"]["source"] == "1234" and zb_row["nwk"]["sequence"] == 2
    aps_row = zb_row["aps"]
    assert aps_row["key_source"] == "default" and aps_row["aps_command"] == "transport_key"
    assert aps_row["key_hex"] == bytes(range(16)).hex()
    assert aps_row["key_type_name"] == "standard_network"
    assert aps_row["key_sequence"] == 9
    assert aps_row["destination"] == bytes(range(16, 24))[::-1].hex()
    assert zb_row["key_source"] == "default"
    assert zb_row["frame_hex"] == zb_frame.hex()
    assert "encrypted" not in zb_row

    # Unknown APS key: header kept, ciphertext and frame_hex withheld.
    wrong_key = bytes.fromhex("00112233445566778899aabbccddeeff")
    bad_enc = _aps_ccm_encrypt(wrong_key, nonce, aad, plain)
    bad_aps = bytes([0x21, aps_counter]) + aad[2:] + bad_enc
    bad_nwk = nwk[:8] + bad_aps
    bad_frame = (0xA801).to_bytes(2, "little") + b"\x37\x34\x12\x78\x56\xcd\xab\x34\x12" + bad_nwk
    bad_row = listen_sun.header(bad_frame + b"\x00\x00")
    assert bad_row["nwk"]["source"] == "1234" and "key_hex" not in bad_row
    assert "frame_hex" not in bad_row and "encrypted" not in bad_row

    db_path = tmp_path / "zigbee-new.db"
    recording = {
        "path": str(tmp_path / "invented.sigmf-meta"),
        "start": "2000-01-01T00:00:00Z",
    }
    stored_rows = [
        (
            "messages",
            {
                **row,
                "utc": "2000-01-01T00:00:00.001+00:00",
                "frequency_hz": 100_000_000,
                "mode": "ieee802154",
                "check": "IEEE 802.15.4 FCS",
                "passed": True,
            },
        )
        for row in (mic_row, zb_row, bad_row)
    ]
    with listen_store.run(db_path, {}) as (db, run_id):
        listen_store.write(db, run_id, tmp_path, stored_rows, recording)
    with closing(sqlite3.connect(db_path)) as db:
        assert db.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 3


def test_802154_zigbee_aps_level4_requires_validated_plaintext(tmp_path):
    import json
    import sqlite3
    from contextlib import closing

    from airsweeper import listen_802154, listen_store

    default_key = bytes.fromhex("5a6967426565416c6c69616e63653039")
    wrong_key = bytes.fromhex("00112233445566778899aabbccddeeff")
    src64 = bytes.fromhex("0102030405060708")
    counter = 0x11223344
    aps_counter = 7
    plain = (
        bytes([5, 1]) + bytes(range(16)) + bytes([9]) + bytes(range(16, 24)) + bytes(range(24, 32))
    )
    sec_ctrl = 0x24  # APS security level 4 encrypts without a MIC.

    def frame_for(aps: bytes):
        nwk = (
            (0x0008).to_bytes(2, "little")
            + (0x0000).to_bytes(2, "little")
            + (0x1234).to_bytes(2, "little")
            + bytes([1, 2])
            + aps
        )
        return _wp_frame(0xA801, b"\x37\x34\x12\x78\x56\xcd\xab\x34\x12" + nwk)

    def aps_for(prefix: bytes, key: bytes, payload: bytes) -> bytes:
        aad = prefix + bytes([sec_ctrl]) + counter.to_bytes(4, "little") + src64
        nonce = src64 + counter.to_bytes(4, "little") + bytes([sec_ctrl])
        encrypted = _aps_ccm_encrypt(key, nonce, aad, payload, mic_len=0)
        return prefix + bytes([sec_ctrl]) + counter.to_bytes(4, "little") + src64 + encrypted

    # A level 4 command frame encrypted with a different key decrypts under the
    # default key to bytes that do not validate as a transport-key command.
    command_prefix = bytes([0x21, aps_counter])
    iq_bad, _ = frame_for(aps_for(command_prefix, wrong_key, plain))
    [(_, _, bad_row)] = listen_802154.read(iq_bad, 4_000_000, "ieee802154")
    assert bad_row["aps"]["security_level"] == 4
    assert "key_source" not in bad_row["aps"] and "key_source" not in bad_row
    assert {"key_hex", "transport_key", "frame_hex"}.isdisjoint(bad_row)
    assert "encrypted" not in bad_row

    # A level 4 data frame with the default key has no independent plaintext
    # check, so its payload stays protected even though decryption returns bytes.
    data_prefix = bytes([0x20, 1]) + b"\x00\x00" + b"\x00\x00" + bytes([1, aps_counter])
    iq_data, _ = frame_for(aps_for(data_prefix, default_key, b"application payload"))
    [(_, _, data_row)] = listen_802154.read(iq_data, 4_000_000, "ieee802154")
    assert data_row["aps"]["security_level"] == 4
    assert "key_source" not in data_row["aps"] and "key_source" not in data_row
    assert "frame_hex" not in data_row

    # A complete transport-key command decrypted with the default key is
    # independent plaintext validation, so this MIC-less frame still decodes.
    iq_good, good_frame = frame_for(aps_for(command_prefix, default_key, plain))
    [(_, _, good_row)] = listen_802154.read(iq_good, 4_000_000, "ieee802154")
    assert good_row["aps"]["key_source"] == "default"
    assert good_row["aps"]["aps_command"] == "transport_key"
    assert good_row["aps"]["key_hex"] == bytes(range(16)).hex()
    assert good_row["key_source"] == "default"
    assert good_row["frame_hex"] == good_frame.hex()

    # Neither protected frame retains raw ciphertext in the private store.
    db_path = tmp_path / "zigbee-level4.db"
    recording = {"path": str(tmp_path / "invented.sigmf-meta"), "start": "2000-01-01T00:00:00Z"}
    stored_rows = [
        (
            "messages",
            {
                **row,
                "utc": "2000-01-01T00:00:00.001+00:00",
                "frequency_hz": 100_000_000,
                "mode": "ieee802154",
                "check": "IEEE 802.15.4 FCS",
                "passed": True,
            },
        )
        for row in (bad_row, data_row)
    ]
    with listen_store.run(db_path, {}) as (db, run_id):
        listen_store.write(db, run_id, tmp_path, stored_rows, recording)
    with closing(sqlite3.connect(db_path)) as db:
        stored = db.execute("SELECT raw, fields FROM messages").fetchall()
    assert len(stored) == 2
    assert all(raw is None for raw, _ in stored)
    for _, fields in stored:
        decoded = json.loads(fields)
        assert "key_source" not in decoded and "key_hex" not in decoded
        assert "frame_hex" not in decoded


def test_802154_zigbee_implicit_security_level_zero(tmp_path):
    import json
    import sqlite3
    from contextlib import closing

    from airsweeper import listen_802154, listen_store, listen_sun

    default_key = bytes.fromhex("5a6967426565416c6c69616e63653039")
    wrong_key = bytes.fromhex("00112233445566778899aabbccddeeff")
    src64 = bytes.fromhex("0102030405060708")
    counter = 0x11223344
    aps_counter = 7
    mac_prefix = b"\x37\x34\x12\x78\x56\xcd\xab\x34\x12"

    # NWK security level 0 is implicit ENC-MIC32, not clear APS bytes.
    raw_sec_ctrl = 0x20
    fake_aps = bytes([0x00, 0x01, 0x34, 0x12, 0x04, 0x00, 0x05, 0x06]) + b"ENCRYPTED-APS"
    nwk = (
        (0x0208).to_bytes(2, "little")
        + (0x0000).to_bytes(2, "little")
        + (0x1234).to_bytes(2, "little")
        + bytes([1, 2, raw_sec_ctrl])
        + counter.to_bytes(4, "little")
        + src64
        + fake_aps
    )
    iq_nwk, nwk_frame = _wp_frame(0xA801, mac_prefix + nwk)
    direct = listen_sun.header(nwk_frame)
    assert direct["nwk"]["security_level"] == 5
    assert "aps" not in direct and "frame_hex" not in direct
    assert fake_aps.hex() not in repr(direct)
    [(_, _, nwk_row)] = listen_802154.read(iq_nwk, 4_000_000, "ieee802154")
    assert nwk_row["nwk"]["security_level"] == 5
    assert "aps" not in nwk_row and "frame_hex" not in nwk_row
    assert fake_aps.hex() not in repr(nwk_row)

    # APS security level 0 is implicit ENC-MIC32 too. A default-key
    # transport-key command must decrypt and verify its MIC.
    plain = (
        bytes([5, 1]) + bytes(range(16)) + bytes([9]) + bytes(range(16, 24)) + bytes(range(24, 32))
    )
    effective_sec_ctrl = 0x25
    aad = bytes([0x21, aps_counter, effective_sec_ctrl]) + counter.to_bytes(4, "little") + src64
    nonce = src64 + counter.to_bytes(4, "little") + bytes([effective_sec_ctrl])
    encrypted = _aps_ccm_encrypt(default_key, nonce, aad, plain)
    good_aps = (
        bytes([0x21, aps_counter, raw_sec_ctrl]) + counter.to_bytes(4, "little") + src64 + encrypted
    )
    nwk_prefix = (
        (0x0008).to_bytes(2, "little")
        + (0x0000).to_bytes(2, "little")
        + (0x1234).to_bytes(2, "little")
        + bytes([1, 2])
    )
    iq_good, good_frame = _wp_frame(0xA801, mac_prefix + nwk_prefix + good_aps)
    [(_, _, good_row)] = listen_802154.read(iq_good, 4_000_000, "ieee802154")
    assert good_row["aps"]["security_level"] == 5
    assert good_row["aps"]["key_source"] == "default"
    assert good_row["aps"]["aps_command"] == "transport_key"
    assert good_row["aps"]["key_hex"] == bytes(range(16)).hex()
    assert good_row["key_source"] == "default"
    assert good_row["frame_hex"] == good_frame.hex()

    bad_encrypted = _aps_ccm_encrypt(wrong_key, nonce, aad, plain)
    bad_aps = (
        bytes([0x21, aps_counter, raw_sec_ctrl])
        + counter.to_bytes(4, "little")
        + src64
        + bad_encrypted
    )
    iq_bad, _ = _wp_frame(0xA801, mac_prefix + nwk_prefix + bad_aps)
    [(_, _, bad_row)] = listen_802154.read(iq_bad, 4_000_000, "ieee802154")
    assert bad_row["aps"]["security_level"] == 5
    assert "key_source" not in bad_row["aps"] and "key_source" not in bad_row
    assert {"key_hex", "transport_key", "frame_hex"}.isdisjoint(bad_row)

    db_path = tmp_path / "zigbee-implicit.db"
    recording = {
        "path": str(tmp_path / "invented.sigmf-meta"),
        "start": "2000-01-01T00:00:00Z",
    }
    stored_rows = [
        (
            "messages",
            {
                **row,
                "utc": "2000-01-01T00:00:00.001+00:00",
                "frequency_hz": 100_000_000,
                "mode": "ieee802154",
                "check": "IEEE 802.15.4 FCS",
                "passed": True,
            },
        )
        for row in (nwk_row, bad_row, good_row)
    ]
    with listen_store.run(db_path, {}) as (db, run_id):
        listen_store.write(db, run_id, tmp_path, stored_rows, recording)
    with closing(sqlite3.connect(db_path)) as db:
        stored = db.execute("SELECT raw, fields FROM messages ORDER BY id").fetchall()
    assert len(stored) == 3
    assert stored[0][0] is None and stored[1][0] is None
    assert stored[2][0] == good_frame
    nwk_stored = json.loads(stored[0][1])
    assert "aps" not in nwk_stored and "frame_hex" not in nwk_stored
    bad_stored = json.loads(stored[1][1])
    assert "frame_hex" not in bad_stored and "key_source" not in bad_stored
    good_stored = json.loads(stored[2][1])
    assert good_stored["key_source"] == "default" and "frame_hex" in good_stored


def test_802154_zigbee_nwk_command_does_not_reach_aps_parser():
    from airsweeper import listen_802154, listen_sun

    # A clear NWK Route Record command (frame type 1) carries eighteen relay
    # addresses whose first address is 0x0105. Its command body must stay a
    # NWK command and never be decoded as an APS transport-key frame.
    relays = bytes([0x05, 0x01]) + bytes(range(2, 36))
    payload = bytes([0x05, 18]) + relays
    nwk = (
        (0x0009).to_bytes(2, "little")
        + (0x0000).to_bytes(2, "little")
        + (0x1234).to_bytes(2, "little")
        + bytes([1, 2])
        + payload
    )
    iq, frame = _wp_frame(0xA801, b"\x37\x34\x12\x78\x56\xcd\xab\x34\x12" + nwk)

    direct = listen_sun.header(frame)
    assert direct["nwk"]["frame_type"] == "command"
    assert direct["nwk"]["source"] == "1234"
    assert {"aps", "transport_key", "key_source", "key_hex"}.isdisjoint(direct)
    assert direct["frame_hex"] == frame[:-2].hex()

    [(_, check, row)] = listen_802154.read(iq, 4_000_000, "ieee802154")
    assert check == "IEEE 802.15.4 FCS"
    assert row["nwk"]["frame_type"] == "command" and row["nwk"]["source"] == "1234"
    assert {"aps", "transport_key", "key_source", "key_hex"}.isdisjoint(row)
    assert row["frame_hex"] == frame.hex()


def test_802154_6lowpan_first_fragment_retains_frame_hex():
    from airsweeper import listen_802154, listen_sun

    # RFC 4944 section 5.3 first fragment of a 306-byte IPv6 datagram:
    # FRAG1 dispatch 0xC1 with datagram_size 306 (0x132) starts c1 32.
    mac_head = (0xA801).to_bytes(2, "little") + b"\x37\x34\x12\x78\x56\xcd\xab\x34\x12"
    payload = bytes.fromhex("c1 32 34 12") + bytes(79)
    iq, frame = _wp_frame(0xA801, mac_head[2:] + payload)
    assert len(frame) == 96

    direct = listen_sun.header(frame)
    assert {"nwk", "aps", "transport_key", "key_source"}.isdisjoint(direct)
    assert direct["frame_hex"] == frame[:-2].hex()

    [(_, check, row)] = listen_802154.read(iq, 4_000_000, "ieee802154")
    assert check == "IEEE 802.15.4 FCS"
    assert {"nwk", "aps", "transport_key", "key_source"}.isdisjoint(row)
    assert row["frame_hex"] == frame.hex()


def test_802154_beacon_gts_descriptors_before_pending_addresses(tmp_path):
    import json
    import sqlite3
    from contextlib import closing

    from airsweeper import listen_802154, listen_store, listen_sun

    addr = b"\x12\x13"
    spec = (0xC000 | 0x000F | 0x0020).to_bytes(2, "little")
    zflags = 2 | (2 << 4) | 0x0400 | (3 << 11) | 0x8000
    zigbee_payload = (
        bytes([0])
        + zflags.to_bytes(2, "little")
        + bytes(range(1, 9))
        + b"\x11\x22\x33"
        + bytes([9])
    )
    beacon_body = (
        spec
        + bytes([0x01])
        + bytes([0x01])
        + bytes([0x34, 0x12, 0x21])
        + bytes([0x02])
        + bytes([0x78, 0x56, 0xBC, 0x9A])
        + zigbee_payload
    )
    fields = b"\x2a\xcd\xab" + addr + beacon_body
    iq, frame = _wp_frame(0x9000, fields)

    direct = listen_sun.header(frame)["beacon"]
    assert direct["gts_count"] == 1
    assert direct["gts_directions"] == 0x01
    assert direct["gts_descriptors"] == [{"address": "1234", "slot": 1, "length": 2}]
    assert direct["pending_short"] == 2 and direct["pending_long"] == 0
    assert direct["pending_short_addresses"] == ["5678", "9abc"]
    assert direct["protocol"] == "zigbee" and direct["epid"] == "0807060504030201"

    [(_, check, row)] = listen_802154.read(iq, 4_000_000, "ieee802154")
    assert check == "IEEE 802.15.4 FCS"
    beacon = row["beacon"]
    assert beacon["gts_descriptors"] == [{"address": "1234", "slot": 1, "length": 2}]
    assert beacon["pending_short_addresses"] == ["5678", "9abc"]
    assert beacon["protocol"] == "zigbee" and beacon["update_id"] == 9
    assert row["frame_hex"] == frame.hex()

    db_path = tmp_path / "gts-beacon.db"
    recording = {
        "path": str(tmp_path / "invented.sigmf-meta"),
        "start": "2000-01-01T00:00:00Z",
    }
    stored_rows = [
        (
            "messages",
            {
                **row,
                "utc": "2000-01-01T00:00:00.001+00:00",
                "frequency_hz": 100_000_000,
                "mode": "ieee802154",
                "check": "IEEE 802.15.4 FCS",
                "passed": True,
            },
        )
    ]
    with listen_store.run(db_path, {}) as (db, run_id):
        listen_store.write(db, run_id, tmp_path, stored_rows, recording)
    with closing(sqlite3.connect(db_path)) as db:
        [(raw, fields_json)] = db.execute("SELECT raw, fields FROM messages").fetchall()
    assert raw == frame
    stored = json.loads(fields_json)
    assert stored["beacon"]["gts_descriptors"] == [{"address": "1234", "slot": 1, "length": 2}]
    assert stored["beacon"]["pending_short_addresses"] == ["5678", "9abc"]


def test_802154_mac_command_and_meshcore_opaque_types_keep_frame_hex():
    from airsweeper import listen_sun
    from airsweeper.lora_body import _meshcore

    # IEEE 802.15.4-2006 command frame carrying a Data Request command id.
    mac_command = (
        (0x9803).to_bytes(2, "little") + b"\x01\x34\x12\x78\x56\xcd\xab\x34\x12" + bytes([0x04])
    )
    parsed = listen_sun.header(mac_command + b"\x00\x00")
    assert parsed["command"]["id"] == 4
    assert parsed["command"]["name"] == "data_request"
    assert parsed["mac"]["command"] == "data_request"
    assert parsed["frame_hex"] == mac_command.hex()

    # MeshCore path keeps the clear hashes and MAC but withholds the encrypted
    # returned path from frame_hex. Multipart ACK and raw custom keep bytes.
    path_body = bytes([0x22, 0x00, 0x01, 0x02, 0xAA, 0xBB]) + b"returned-path-secret"
    path = _meshcore(path_body)
    assert path["payload_type"] == "path" and "frame_hex" not in path
    assert path["destination_hash"] == "01" and path["source_hash"] == "02"
    assert path["cipher_mac"] == "aabb"
    assert b"returned-path-secret".hex() not in repr(path)

    multipart_body = bytes([0x2A, 0x00, 0x13, 0x11, 0x22, 0x33, 0x44])
    multipart = _meshcore(multipart_body)
    assert multipart["payload_type"] == "multipart"
    assert multipart["frame_hex"] == multipart_body.hex()
    assert multipart["multipart_type"] == "ack"
    assert multipart["ack_checksum"] == 0x44332211

    raw_body = bytes([0x3E, 0x00]) + b"invented"
    raw = _meshcore(raw_body)
    assert raw["payload_type"] == "raw_custom"
    assert raw["frame_hex"] == raw_body.hex()
    assert raw["custom_hex"] == b"invented".hex()
