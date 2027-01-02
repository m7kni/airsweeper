"""Invented frames for the clear HomeMatic, EnOcean, Sigfox, Z-Wave, RAMSES and KNX decoders."""

import json
from binascii import crc_hqx

import numpy as np
import pytest

from airsweeper import (
    listen_enocean,
    listen_fields,
    listen_home,
    listen_knx,
    listen_metadata,
    listen_sigfox,
    listen_srd,
)
from airsweeper.synth import srd


def persisted(row, protocol):
    out = listen_metadata.normalise(row, protocol, "messages")
    json.dumps(out, ensure_ascii=False, allow_nan=False)
    assert out.get("parties") and out.get("frame_hex")
    return out


def bidcos_wave(raw, *, bad=False):
    chain = bytearray([raw[0] ^ 0x76])
    for byte in raw[1:-1]:
        chain.append(byte ^ ((chain[-1] + 0xDC) % 256))
    chain.append(raw[-1] ^ raw[1])
    return srd._e9ca_packet(bytes(chain), bad)


def bidcos_read(raw):
    wave = np.pad(bidcos_wave(raw), 4000)
    return list(listen_srd.read(wave, 240000, "e9ca"))


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (
            bytes([5, 0x84, 0x70, 0x11, 0x22, 0x33, 0xBB, 0xCC, 0xDD, 0x00, 0xC8, 0x40]),
            {"temperature_C": 20.0, "humidity_pct": 64},
        ),
        (
            bytes([5, 0x84, 0x53, 0x11, 0x22, 0x33, 0, 0, 0, 0x01, 0x01, 0x00, 0xD7]),
            {"temperature_C": 21.5},
        ),
        (
            bytes([5, 0x84, 0x58, 0x11, 0x22, 0x33, 0, 0, 0, 0x01, 0x80]),
            {"valve_pct": 50},
        ),
        (
            bytes([5, 0x84, 0x59, 0x11, 0x22, 0x33, 0, 0, 0, 0x84]),
            {"setpoint_C": 16.5, "mode": "auto"},
        ),
        (
            bytes([5, 0x84, 0x10, 0x11, 0x22, 0x33, 0, 0, 0, 0x06, 0x01, 0x80, 0x00, 0x00]),
            {"channel": 1, "level_pct": 64},
        ),
        (
            bytes([5, 0x84, 0x5E, 0x11, 0x22, 0x33, 0, 0, 0, 0x00, 0x03, 0xE8, 0x00, 0x27, 0x10]),
            {"energy_Wh": 100, "power_W": 100},
        ),
        (
            bytes([5, 0x84, 0x40, 0x11, 0x22, 0x33, 0, 0, 0, 0x41, 0x02]),
            {"channel": 1, "state": "Long"},
        ),
        (
            bytes([5, 0x84, 0x41, 0x11, 0x22, 0x33, 0, 0, 0, 0x01, 0x02, 0xC8]),
            {"channel": 1, "state": "open", "contact": "open"},
        ),
    ],
)
def test_bidcos_clear_frames(raw, expected):
    [(_, check, row)] = bidcos_read(raw)
    assert check == "CRC-16/CMS" and row["type"] == "BidCoS"
    assert {"scheme": "bidcos", "value": "112233", "role": "device"} in row["parties"]
    if any(raw[6:9]):
        assert {"scheme": "bidcos", "value": "bbccdd", "role": "device"} in row["parties"]
    assert row.get("key_source") is None and not row.get("encrypted")
    for key, value in expected.items():
        assert row[key] == value
    out = persisted(row, "e9ca")
    if out.get("measurements"):
        assert {item["name"] for item in out["measurements"]} == {
            item["name"] for item in row["measurements"]
        }


def test_bidcos_kfm100_payload_precedes_temperature_layout():
    p = bytes.fromhex("01410200000001")
    raw = bytes([5, 0x84, 0x53, 0x11, 0x22, 0x33, 0xAA, 0xBB, 0xCC]) + p
    [(_, check, row)] = bidcos_read(raw)
    assert check == "CRC-16/CMS" and row["type"] == "BidCoS"
    assert row["subtype"] == "sensor_data_kfm100" and row["raw_value"] == 1152
    assert not row.get("measurements")
    assert not any(key.startswith("temperature") for key in row)
    persisted(row, "e9ca")


def test_bidcos_thsensor_temperature_layout_still_parses():
    p = bytes.fromhex("010100D7")
    raw = bytes([5, 0x84, 0x53, 0x11, 0x22, 0x33, 0xAA, 0xBB, 0xCC]) + p
    [(_, check, row)] = bidcos_read(raw)
    assert check == "CRC-16/CMS" and row["subtype"] == "sensor_data"
    assert row["temperature_C"] == 21.5 and "raw_value" not in row
    assert row["measurements"] == [{"name": "temperature_C", "unit": "°C", "value": 21.5}]
    persisted(row, "e9ca")


def test_bidcos_default_aes_signature_and_challenge():
    key = listen_srd._BIDCOS_DEFAULT_KEY
    base = bytes([5, 0x84, 0x70, 0x11, 0x22, 0x33, 0, 0, 0, 0x00, 0xC8, 0x40])
    counter = bytes.fromhex("1234")
    iv = b"\x49" + base[3:9] + counter + base[0:1] + b"\x00\x00\x00\x00\x00\x05"
    ivc = listen_srd._aes_encrypt_block(iv, key)
    block = (base[0:2] + base[9:])[:16].ljust(16, b"\x00")
    cbc = listen_srd._aes_encrypt_block(bytes(block[i] ^ ivc[i] for i in range(16)), key)
    [(_, check, signed)] = bidcos_read(base + counter + cbc[12:16])
    assert check and signed["key_source"] == "default"
    assert signed["aes_signature"] == "valid" and signed["aes_verified"] is True
    assert signed["temperature_C"] == 20.0 and not signed.get("encrypted")

    device, ccu = bytes.fromhex("112233"), bytes.fromhex("aabbcc")
    original = bytes([7, 0x20, 0x40]) + ccu + device + bytes([0x01, 0x02])
    challenge = bytes.fromhex("010203040506")
    temp = bytearray(key)
    for i in range(6):
        temp[i] ^= challenge[i]
    iv = original[10:].ljust(16, b"\x00")[:16]
    plain = bytes.fromhex("a1b2c3d4e5f6") + original[:10]
    first = listen_srd._aes_encrypt_block(plain, bytes(temp))
    first = bytes(first[i] ^ iv[i] for i in range(16))
    response = listen_srd._aes_encrypt_block(first, bytes(temp))
    challenge_frame = bytes([7, 0x20, 0x02]) + device + ccu + bytes([0x04]) + challenge + b"\x00"
    response_frame = bytes([7, 0x20, 0x03]) + ccu + device + response
    waves = [
        np.pad(bidcos_wave(frame), 4000) for frame in (original, challenge_frame, response_frame)
    ]
    rows = list(listen_srd.read(np.concatenate(waves), 240000, "e9ca"))
    assert [row[2]["message_name"] for row in rows] == ["remote_event", "response", "response_aes"]
    assert rows[1][2]["key_source"] == "default" and rows[1][2]["key_number"] == 0
    assert rows[2][2]["key_source"] == "default" and rows[2][2]["aes_verified"] is True
    assert rows[2][2]["auth_hex"] and not rows[2][2].get("encrypted")
    persisted(rows[2][2], "e9ca")


def test_bidcos_unknown_key_headers_survive_visibility_and_harvest():
    from types import SimpleNamespace

    from airsweeper.harvest.events import packet_events
    from airsweeper.sigmf import Meta

    raw = bytes([7, 0x84, 0x03, 0x11, 0x22, 0x33, 0xAA, 0xBB, 0xCC]) + bytes(range(16))
    wave = np.pad(bidcos_wave(raw), 4000)
    [(delay, check, row)] = list(listen_srd.read(wave, 240000, "e9ca"))
    assert check == "CRC-16/CMS"
    assert row["encrypted"] is True and row["header_only"] is True
    assert row["type"] == "BidCoS" and row["subtype"] == "aes_response"
    assert row["source"] == "112233" and row["destination"] == "aabbcc"
    assert row["counter"] == 7 and row["key_source"] == "unknown"
    assert row["parties"] == [
        {"scheme": "bidcos", "value": "112233", "role": "device"},
        {"scheme": "bidcos", "value": "aabbcc", "role": "device"},
    ]
    withheld = {
        "frame_hex",
        "body_hex",
        "decoded_hex",
        "raw_hex",
        "payload_hex",
        "aes_response_hex",
    }
    assert not withheld & row.keys()

    [(vdelay, vcheck, visible)] = list(listen_fields.packets(wave, 240000, "e9ca"))
    assert (vdelay, vcheck) == (delay, check)
    for key in (
        "encrypted",
        "header_only",
        "type",
        "subtype",
        "message_type",
        "message_name",
        "counter",
        "control",
        "source",
        "destination",
        "parties",
        "key_source",
    ):
        assert visible[key] == row[key]
    assert not withheld & visible.keys()

    meta = Meta("generated", "cf32_le", 240000, 868_300_000, 0, "2000-01-01T00:00:00Z", "gen")
    channel = SimpleNamespace(
        times=[SimpleNamespace(start=0)], candidate=SimpleNamespace(centre_hz=868_300_000)
    )
    [(kind, event)] = packet_events(meta, channel, "packet-e9ca", True, [(vdelay, vcheck, visible)])
    assert kind == "messages" and event["passed"]
    decoded = event["decoded"]
    assert decoded["encrypted"] is True and decoded["header_only"] is True
    assert decoded["source"] == "112233" and decoded["destination"] == "aabbcc"
    assert decoded["counter"] == 7 and decoded["key_source"] == "unknown"
    assert decoded["parties"] == row["parties"]
    assert not any(key.endswith("_hex") for key in decoded)


def _crc8(data):
    check = 0
    for byte in data:
        check ^= byte
        for _ in range(8):
            check = ((check << 1) ^ (7 if check & 128 else 0)) & 255
    return check


def erp1_wave(packet, *, legacy=False):
    packet = list(packet)
    packet.append(sum(packet) & 255 if legacy else _crc8(packet))
    bits = "101010101001"
    for i, byte in enumerate(packet):
        word = f"{byte:08b}"
        bits += word[:3] + str(1 - int(word[2])) + word[3:6] + str(1 - int(word[5])) + word[6:]
        bits += "10" if i == len(packet) - 1 else "01"
    return np.repeat(1 - np.array([int(c) for c in bits]), 4).astype("c8")


def test_enocean_clear_rorgs_and_eeps():
    teach = bytes([0xA5, 0x08, 0x08, 0x08, 0x80, 1, 2, 3, 4, 0x80])
    contact = bytes([0xD5, 0x09, 1, 2, 3, 4, 0x80])
    rocker = bytes([0xF6, 0x34, 1, 2, 3, 4, 0x80])
    bits_value = (
        (600 << 62)
        | (100 << 54)
        | (1000 << 37)
        | (1 << 35)
        | (700 << 25)
        | (500 << 15)
        | (500 << 5)
        | (1 << 4)
    )
    vld = bytes([0xD2, *bits_value.to_bytes(9, "big"), 1, 2, 3, 4, 0x80])
    other = bytes([0xD1, 16, 32, 48, 64, 1, 2, 3, 4, 0x80])
    # Teach-in carries its EEP explicitly. Ordinary frames keep raw payload only
    # until the sender's EEP is known from teach-in or configuration.
    for packet, expected in (
        (teach, {"rorg": 0xA5, "learn": True, "rorg_func": 2, "rorg_type": 1, "manufacturer": 8}),
        (contact, {"rorg": 0xD5}),
        (rocker, {"rorg": 0xF6}),
        (vld, {"rorg": 0xD2}),
        (other, {"rorg": 0xD1}),
    ):
        wave = np.pad(erp1_wave(packet), 4000)
        [(_, check, row)] = list(listen_fields.packets(wave, 500000, "enocean"))
        assert check == "ERP1 CRC-8" and row["rorg"] == expected["rorg"]
        for key, value in expected.items():
            assert row[key] == value
        out = persisted(row, "enocean")
        if row.get("measurements"):
            assert len(out["measurements"]) == len(row["measurements"])
    for packet, eep, expected in (
        (contact, "D5-00-01", {"contact": "closed", "contact_closed": True}),
        (rocker, "F6-02-01", {"r1": 1, "r2": 2, "pressed": True}),
        (
            vld,
            "D2-14-41",
            {
                "temperature_C": 20.0,
                "humidity_pct": 50.0,
                "illumination_lx": 1000,
                "acceleration_x_g": 1.0,
                "contact": "closed",
            },
        ),
    ):
        wave = np.pad(erp1_wave(packet), 4000)
        [(_, check, row)] = list(
            listen_fields.packets(wave, 500000, "enocean", eep_context={"01020304": eep})
        )
        assert check == "ERP1 CRC-8" and row["eep"] == eep
        for key, value in expected.items():
            assert row[key] == value
        persisted(row, "enocean")
    for rorg in range(0x30, 0x36):
        bad = np.pad(erp1_wave(bytes([rorg, 16, 32, 48, 64, 1, 2, 3, 4, 0x80])), 4000)
        assert not list(listen_enocean.read(bad, 500000, "enocean"))


def test_enocean_vld_requires_sender_eep_context():
    bits_value = (
        (600 << 62)
        | (100 << 54)
        | (1000 << 37)
        | (1 << 35)
        | (700 << 25)
        | (500 << 15)
        | (500 << 5)
        | (1 << 4)
    )
    vld = bytes([0xD2, *bits_value.to_bytes(9, "big"), 1, 2, 3, 4, 0x80])
    for payload in (
        vld,
        bytes([0xD2, 0x04, 0x01, 0x32, 1, 2, 3, 4, 0x80]),
        bytes([0xD2, 0x32, 0x32, 0x00, 0x01, 1, 2, 3, 4, 0x80]),
    ):
        wave = np.pad(erp1_wave(payload), 4000)
        [(_, check, row)] = list(listen_fields.packets(wave, 500000, "enocean"))
        assert check == "ERP1 CRC-8" and row["rorg"] == 0xD2
        assert row["data_hex"] == payload[1:-5].hex() and row["frame_hex"]
        assert "measurements" not in row
        assert (
            not {
                "eep",
                "temperature_C",
                "humidity_pct",
                "illumination_lx",
                "acceleration_x_g",
                "contact",
                "level_pct",
                "position_pct",
                "angle_pct",
            }
            & row.keys()
        )
    wave = np.pad(erp1_wave(vld), 4000)
    [(_, _, row)] = list(
        listen_fields.packets(wave, 500000, "enocean", eep_context={"01020304": "D2-14-41"})
    )
    assert row["eep"] == "D2-14-41" and row["temperature_C"] == 20.0


def test_sigfox_clear_payload_excludes_cmac():
    content = bytes(
        [
            0xC0,
            0x12,
            0x78,
            0x56,
            0x34,
            0x12,
            0xAA,
            0xBB,
            0xCC,
            0xDD,
            0xEE,
            0x01,
            0x02,
            0x03,
            0x04,
            0x05,
        ]
    )
    frame = content + ((crc_hqx(content, 0) ^ 0xFFFF).to_bytes(2, "big"))
    bits = np.unpackbits(np.frombuffer(frame, dtype=np.uint8))
    row = listen_sigfox._check(bits, 3)
    assert row and row["payload_hex"] == "aabbccddee"
    assert row["payload_bytes"] == 5 and row["frame_hex"] == frame.hex()
    assert "body_hex" not in row and not row["mac_checked"]
    persisted(row, "sigfox")


def zwave_wave(frame, rate="R2"):
    baud, deviation, bt, preamble = {
        "R1": (19_200, 20_000, 0.0, 10),
        "R2": (40_000, 20_000, 0.0, 10),
        "R3": (100_000, 29_000, 0.6, 40),
    }[rate]
    sps = srd.ZWAVE_RATE[rate] // baud
    bits = srd._bits([0x55] * preamble + [0xF0, *frame])
    upper = 1 - bits
    if rate == "R1":
        upper = np.concatenate([np.stack([bits, upper], axis=1).ravel(), np.zeros(16, np.uint8)])
    return srd.gfsk(upper, sps, sps * baud, deviation, bt)


def test_zwave_clear_commands_routed_and_security_header_only():
    clear_cases = [
        ([0x31, 0x05, 0x01, 0x22, 0x00, 0xD7], "temperature_C", 21.5),
        ([0x32, 0x02, 0x01, 0x11, 0x64], "power_W", 100.0),
        ([0x80, 0x03, 0x50], "battery_pct", 80),
        ([0x43, 0x03, 0x01, 0x22, 0x00, 0xD7], "setpoint_C", 21.5),
    ]
    for body, name, value in clear_cases:
        frame = srd.zwave_frame([1, 2, 3, 4], 1, body, "R2")
        wave = np.pad(zwave_wave(frame), 4000)
        [(_, check, row)] = list(listen_home.read(wave, 400000, "zwave"))
        assert check == "XOR-8" and row["command_class"] == body[0]
        assert row["measurements"] == [
            {"name": name, "unit": row["measurements"][0]["unit"], "value": value}
        ]
        persisted(row, "zwave")
    for body, key, value in (
        ([0x25, 0x03, 0xFF], "state", "on"),
        ([0x30, 0x03, 0x00, 0x06], "sensor_type", 6),
    ):
        frame = srd.zwave_frame([1, 2, 3, 4], 1, body, "R2")
        wave = np.pad(zwave_wave(frame), 4000)
        [(_, check, row)] = list(listen_home.read(wave, 400000, "zwave"))
        assert check and row[key] == value
    notify = [0x71, 0x05, 0, 0, 0, 0xFF, 6, 0x16, 0x00]
    frame = srd.zwave_frame([1, 2, 3, 4], 1, notify, "R2")
    wave = np.pad(zwave_wave(frame), 4000)
    [(_, check, row)] = list(listen_home.read(wave, 400000, "zwave"))
    assert check and row["notification_type"] == 6 and row["notification_event"] == 0x16

    payload = [0x31, 0x05, 0x01, 0x22, 0x00, 0xD7]
    routing = [5, 0x00, 0x11, 9, *payload]
    frame = [1, 2, 3, 4, 1, 0xC1, 0x07, 0, *routing]
    frame[7] = len(frame) + 1
    check_byte = 0xFF
    for byte in frame:
        check_byte ^= byte
    frame.append(check_byte)
    wave = np.pad(zwave_wave(frame), 4000)
    [(_, check, routed)] = list(listen_home.read(wave, 400000, "zwave"))
    assert check == "XOR-8" and routed["direction"] == "outbound"
    assert routed["repeaters"] == [9] and routed["hop"] == 1
    assert routed["temperature_C"] == 21.5

    for cc, command in ((0x98, 0x81), (0x98, 0xC1), (0x9F, 0x03)):
        body = [cc, command, 0xAA, 0xBB]
        frame = srd.zwave_frame([1, 2, 3, 4], 1, body, "R2")
        wave = np.pad(zwave_wave(frame), 4000)
        [(_, check, row)] = list(listen_home.read(wave, 400000, "zwave"))
        assert check and row["command_class"] == cc and row["encrypted"] is True
        assert row["header_only"] is True and not row.get("frame_hex")
        assert not {"body_hex", "parameters_hex", "payload_hex"} & row.keys()
        [(_, vcheck, visible)] = list(listen_fields.packets(wave, 400000, "zwave"))
        assert vcheck == check and visible["encrypted"] is True
        assert not {"frame_hex", "body_hex", "parameters_hex", "payload_hex"} & visible.keys()
        assert visible["parties"] == row["parties"]


def test_zwave_security_commands_classified_before_redacting():
    # Routed clear Security NonceGet keeps its frame and parties.
    payload = [0x98, 0x40]
    routing = [5, 0x00, 0x11, 9, *payload]
    frame = [1, 2, 3, 4, 1, 0xC1, 0x07, 0, *routing]
    frame[7] = len(frame) + 1
    check_byte = 0xFF
    for byte in frame:
        check_byte ^= byte
    frame.append(check_byte)
    wave = np.pad(zwave_wave(frame), 4000)
    [(_, check, row)] = list(listen_home.read(wave, 400000, "zwave"))
    assert check == "XOR-8"
    assert row["command_class"] == 0x98 and row["command"] == 0x40
    assert row.get("encrypted") is None and "header_only" not in row
    assert row["frame_hex"] == bytes(frame).hex()
    assert row["parties"] == [
        {"scheme": "zwave", "value": "01020304/1", "role": "sender"},
        {"scheme": "zwave", "value": "01020304/5", "role": "receiver"},
    ]
    [(_, check, visible)] = list(listen_fields.packets(wave, 400000, "zwave"))
    assert check == "XOR-8" and visible["frame_hex"] == row["frame_hex"]
    assert visible["parties"] == row["parties"]

    # Clear Security and Security 2 signalling commands stay clear.
    for cc, command in (
        (0x98, 0x02),
        (0x98, 0x03),
        (0x98, 0x04),
        (0x98, 0x05),
        (0x98, 0x40),
        (0x98, 0x80),
        (0x9F, 0x01),
        (0x9F, 0x02),
    ):
        body = [cc, command, 0x01, 0x02]
        frame = srd.zwave_frame([1, 2, 3, 4], 1, body, "R2")
        wave = np.pad(zwave_wave(frame), 4000)
        [(_, check, row)] = list(listen_home.read(wave, 400000, "zwave"))
        assert check and row["command_class"] == cc and row["command"] == command
        assert row.get("encrypted") is None and row["frame_hex"] == bytes(frame).hex()

    # An S0 encapsulated command with an unknown key keeps only clear outer headers.
    body = [0x98, 0x81, 0xAA, 0xBB, 0xCC]
    frame = srd.zwave_frame([1, 2, 3, 4], 1, body, "R2")
    wave = np.pad(zwave_wave(frame), 4000)
    [(_, check, row)] = list(listen_home.read(wave, 400000, "zwave"))
    assert check == "XOR-8" and row["command_class"] == 0x98 and row["command"] == 0x81
    assert row["encrypted"] is True and row["body_encrypted"] is True
    assert row["header_only"] is True
    assert not {"frame_hex", "body_hex", "parameters_hex", "payload_hex"} & row.keys()
    assert row["parties"] == [
        {"scheme": "zwave", "value": "01020304/1", "role": "sender"},
        {"scheme": "zwave", "value": "01020304/5", "role": "receiver"},
    ]
    assert row["home"] == "01020304" and row["source"] == 1 and row["destination"] == 5
    [(_, vcheck, visible)] = list(listen_fields.packets(wave, 400000, "zwave"))
    assert vcheck == "XOR-8" and visible["encrypted"] is True
    assert not {"frame_hex", "body_hex", "parameters_hex", "payload_hex"} & visible.keys()
    assert visible["parties"] == row["parties"]


@pytest.mark.parametrize("payload", ([0x98, 0x81, 0xAA, 0xBB], [0x9F, 0x03, 0xCC, 0xDD]))
def test_zwave_routed_encrypted_headers_survive_visibility(payload):
    from types import SimpleNamespace

    from airsweeper.harvest.events import packet_events
    from airsweeper.sigmf import Meta

    routing = [5, 0x00, 0x11, 9, *payload]
    frame = [1, 2, 3, 4, 1, 0xC1, 0x07, 0, *routing]
    frame[7] = len(frame) + 1
    check_byte = 0xFF
    for byte in frame:
        check_byte ^= byte
    frame.append(check_byte)
    wave = np.pad(zwave_wave(frame), 4000)
    packets = list(listen_fields.packets(wave, 400000, "zwave"))
    with_checks, counts = listen_fields.packets_with_checks(wave, 400000, "zwave")
    assert counts is None and list(with_checks) == packets
    [(_, check, row)] = packets
    assert check == "XOR-8"
    assert row["encrypted"] is True and row["header_only"] is True
    assert row["command_class"] == payload[0] and row["command"] == payload[1]
    assert row["home"] == "01020304" and row["source"] == 1 and row["destination"] == 5
    assert row["repeaters"] == [9] and row["hop"] == 1 and row["direction"] == "outbound"
    assert row["parties"] == [
        {"scheme": "zwave", "value": "01020304/1", "role": "sender"},
        {"scheme": "zwave", "value": "01020304/5", "role": "receiver"},
    ]
    assert not {"frame_hex", "body_hex", "parameters_hex", "payload_hex"} & row.keys()

    meta = Meta("generated", "cf32_le", 400000, 868_400_000, 0, "2000-01-01T00:00:00Z", "gen")
    channel = SimpleNamespace(
        times=[SimpleNamespace(start=0)], candidate=SimpleNamespace(centre_hz=868_400_000)
    )
    ((kind, event),) = packet_events(meta, channel, "packet-zwave", True, packets)
    assert kind == "messages" and event["passed"]
    decoded = event["decoded"]
    assert decoded["encrypted"] is True and decoded["header_only"] is True
    assert decoded["parties"] == row["parties"] and decoded["repeaters"] == [9]
    assert not {"frame_hex", "body_hex", "parameters_hex", "payload_hex"} & decoded.keys()


def _ram_frame(opcode, payload, header=0x34):
    head = bytes([header, 0, 0, 2]) + bytes.fromhex(opcode)
    raw = head + bytes([len(payload)]) + payload
    return raw + bytes([(-sum(raw)) % 256])


def test_ramses_clear_opcodes_and_opentherm_ids():
    cases = [
        (
            "0004",
            "00004C6F756E67650000000000000000000000000000",
            {"zone_index": 0, "name": "Lounge"},
            {},
        ),
        ("0004", "0107D0", {"zone_index": 1, "setpoint": 20.0}, {"setpoint_C": 20.0}),
        (
            "2349",
            "0008340000003C",
            {"zone_index": 0, "setpoint": 21.0, "mode": "follow_schedule", "duration": 60},
            {"setpoint_C": 21.0},
        ),
        ("2389", "0007D0", {"zone_index": 0, "setpoint": 20.0}, {"setpoint_C": 20.0}),
        ("12B0", "000100", {"zone_index": 0, "window_open": True}, {}),
        ("1298", "0002D0", {"domain_index": 0, "co2_level": 720}, {"co2_ppm": 720}),
    ]
    for opcode, payload, facts, readings in cases:
        row = listen_home.parse_frame(_ram_frame(opcode, bytes.fromhex(payload)))
        assert row and row["frame_hex"]
        for key, value in facts.items():
            assert row["telemetry"][key] == value
        assert {item["name"]: item["value"] for item in row.get("measurements", [])} == readings
        persisted(row, "ramses2")
    vent = bytearray(29)
    vent[1] = 100
    vent[2] = 0x20
    vent[3:5] = (900).to_bytes(2, "big")
    vent[5] = 45
    vent[6] = 60
    vent[7:9] = (2150).to_bytes(2, "big")
    vent[9:11] = (1900).to_bytes(2, "big")
    vent[11:13] = (2050).to_bytes(2, "big")
    vent[13:15] = (1200).to_bytes(2, "big")
    vent[15:17] = (0x8000 | 0x0800).to_bytes(2, "big")
    vent[17] = 100
    vent[18] = 0x17
    vent[19] = 150
    vent[20] = 120
    vent[21:23] = (30).to_bytes(2, "big")
    vent[23] = 50
    vent[24] = 25
    vent[25:27] = (1234).to_bytes(2, "big")
    vent[27:29] = (1500).to_bytes(2, "big")
    row = listen_home.parse_frame(_ram_frame("31DA", bytes(vent)))
    assert row is not None
    assert row["telemetry"]["fan_info"] == "boost"
    assert row["telemetry"]["indoor_temp"] == 20.5 and row["telemetry"]["co2_level"] == 900
    assert {item["name"]: item["value"] for item in row["measurements"]}["co2_ppm"] == 900
    persisted(row, "ramses2")

    for data_id, raw_value, name, divisor in (
        (0x21, 0x0064, "exhaust_temperature_C", 1),
        (0x38, 0x3200, "dhw_setpoint_C", 256),
        (0x39, 0x3800, "ch_max_setpoint_C", 256),
    ):
        body = bytearray([0, 0x40, data_id, raw_value >> 8, raw_value & 0xFF])
        if int.from_bytes(body[1:], "big").bit_count() % 2:
            body[4] ^= 1
        row = listen_home.parse_frame(_ram_frame("3220", bytes(body)))
        assert row is not None
        assert row["measurements"][0]["name"] == name
        assert abs(row["measurements"][0]["value"] - raw_value / divisor) < 0.01
        persisted(row, "ramses2")


def test_ramses_31da_negative_temperatures_and_faults():
    body = bytearray(29)
    body[7:9] = (-3000).to_bytes(2, "big", signed=True)
    body[9:11] = (-3000).to_bytes(2, "big", signed=True)
    body[11:13] = b"\x84\x00"
    body[13:15] = (-3000).to_bytes(2, "big", signed=True)
    row = listen_home.parse_frame(_ram_frame("31DA", bytes(body)))
    assert row is not None
    telemetry = row["telemetry"]
    assert telemetry["exhaust_temp"] == -30.0
    assert telemetry["supply_temp"] == -30.0
    assert telemetry["outdoor_temp"] == -30.0
    assert "outdoor_temp_fault" not in telemetry
    assert telemetry["indoor_temp"] is None
    assert telemetry["indoor_temp_fault"] == "out_of_range_low"
    readings = {item["name"]: item["value"] for item in row["measurements"]}
    assert readings["exhaust_temperature_C"] == -30.0
    assert readings["supply_temperature_C"] == -30.0
    assert readings["outdoor_temperature_C"] == -30.0
    assert "indoor_temperature_C" not in readings
    persisted(row, "ramses2")


def test_ramses_31da_heater_fan_and_flow_faults():
    body = bytearray(29)
    body[19] = 0xF0
    body[20] = 0xF0
    body[23] = 0xF0
    body[24] = 0xF4
    body[25:27] = b"\x80\x00"
    body[27:29] = b"\xf0\x00"
    row = listen_home.parse_frame(_ram_frame("31DA", bytes(body)))
    assert row is not None
    telemetry = row["telemetry"]
    assert telemetry["exhaust_fan_speed"] is None
    assert telemetry["exhaust_fan_speed_fault"] == "short_circuit"
    assert telemetry["supply_fan_speed"] is None
    assert telemetry["supply_fan_speed_fault"] == "short_circuit"
    assert telemetry["post_heat"] is None
    assert telemetry["post_heat_fault"] == "short_circuit"
    assert telemetry["pre_heat"] is None
    assert telemetry["pre_heat_fault"] == "out_of_range_low"
    assert telemetry["supply_flow"] is None
    assert telemetry["supply_flow_fault"] == "short_circuit"
    assert telemetry["exhaust_flow"] is None
    assert telemetry["exhaust_flow_fault"] == "short_circuit"
    names = {item["name"] for item in row["measurements"]}
    assert (
        not {
            "exhaust_fan_pct",
            "supply_fan_pct",
            "post_heat_pct",
            "pre_heat_pct",
            "supply_flow_m3_h",
            "exhaust_flow_m3_h",
        }
        & names
    )
    persisted(row, "ramses2")


def test_ramses_31da_heater_fan_and_flow_valid_readings():
    body = bytearray(29)
    body[19] = 100
    body[20] = 150
    body[23] = 50
    body[24] = 75
    body[25:27] = (500).to_bytes(2, "big")
    body[27:29] = (750).to_bytes(2, "big")
    row = listen_home.parse_frame(_ram_frame("31DA", bytes(body)))
    assert row is not None
    telemetry = row["telemetry"]
    assert telemetry["exhaust_fan_speed"] == 0.5
    assert telemetry["supply_fan_speed"] == 0.75
    assert telemetry["post_heat"] == 0.25
    assert telemetry["pre_heat"] == 0.375
    assert telemetry["supply_flow"] == 5.0
    assert telemetry["exhaust_flow"] == 7.5
    assert not any(key.endswith("_fault") for key in telemetry)
    readings = {item["name"]: item["value"] for item in row["measurements"]}
    assert readings["exhaust_fan_pct"] == 50.0
    assert readings["supply_fan_pct"] == 75.0
    assert readings["post_heat_pct"] == 25.0
    assert readings["pre_heat_pct"] == 37.5
    assert readings["supply_flow_m3_h"] == 5.0
    assert readings["exhaust_flow_m3_h"] == 7.5
    persisted(row, "ramses2")


def test_ramses_31da_air_quality_percentage_and_faults():
    body = bytearray(29)
    body[1:3] = b"\x80\x20"
    row = listen_home.parse_frame(_ram_frame("31DA", bytes(body)))
    assert row is not None
    telemetry = row["telemetry"]
    assert telemetry["air_quality"] == 0.64
    assert telemetry["air_quality_basis"] == "co2"
    assert "air_quality_fault" not in telemetry
    readings = {item["name"]: item["value"] for item in row["measurements"]}
    assert readings["air_quality_pct"] == 64.0
    persisted(row, "ramses2")

    body = bytearray(29)
    body[1:3] = b"\xf0\x20"
    row = listen_home.parse_frame(_ram_frame("31DA", bytes(body)))
    assert row is not None
    telemetry = row["telemetry"]
    assert telemetry["air_quality_fault"] == "short_circuit"
    assert "air_quality" not in telemetry
    readings = {item["name"]: item["value"] for item in row["measurements"]}
    assert "air_quality_pct" not in readings
    persisted(row, "ramses2")


def test_ramses_31da_percentage_fields_accept_0x80():
    body = bytearray(29)
    for idx in (19, 20, 23, 24):
        body[idx] = 0x80
    row = listen_home.parse_frame(_ram_frame("31DA", bytes(body)))
    assert row is not None
    telemetry = row["telemetry"]
    assert telemetry["exhaust_fan_speed"] == 0.64
    assert telemetry["supply_fan_speed"] == 0.64
    assert telemetry["post_heat"] == 0.64
    assert telemetry["pre_heat"] == 0.64
    assert not any(key.endswith("_fault") for key in telemetry)
    readings = {item["name"]: item["value"] for item in row["measurements"]}
    assert readings["exhaust_fan_pct"] == 64.0
    assert readings["supply_fan_pct"] == 64.0
    assert readings["post_heat_pct"] == 64.0
    assert readings["pre_heat_pct"] == 64.0
    persisted(row, "ramses2")


def _knx_link(payload, apci=0x80):
    header = bytes(
        [
            0,
            0x44,
            0xFF,
            3,
            1,
            2,
            3,
            4,
            5,
            6,
            0x94,
            0x12,
            0x34,
            0x56,
            0x78,
            0x60,
            (apci >> 8) & 3,
            apci & 0xFF,
        ]
    )
    data = bytearray(header) + payload
    data[0] = len(data) - 1
    return bytes(data)


def test_knx_group_value_dpts_and_x3d_fields():
    for apci in (0x0080, 0x0040):
        row = listen_knx.link(_knx_link(bytes.fromhex("0C1A"), apci), dpt="9.001")
        assert row["apci"] == apci and row["frame_hex"]
        assert row["dpt"] == "9.001" and row["temperature_C"] == 21.0
        assert row["measurements"] == [{"name": "temperature_C", "unit": "°C", "value": 21.0}]
        persisted(row, "knx-rf")
    assert listen_knx.link(_knx_link(b"\x80"), dpt="5.001")["percent"] == 50.2
    assert listen_knx.link(_knx_link(b"\x01"), dpt="1.001")["value"] is True
    assert listen_knx.link(_knx_link(bytes.fromhex("41480000")), dpt="14.xxx")["value"] == 12.5

    header = [0xC3, 0x17, 0x5A, 0x00, 0x00, 0x00, 0x00, 0x34, 0x12, 0x00, 0x00]
    body = [0x01, 0x02, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x16, 0x31, 0x00, 0x00]
    raw = [0x2A, 0x07]
    frame = [0, 0xFF, 0x01, 0x01, len(header), *header, *body, *raw]
    frame[0] = len(frame) + 2
    crc = crc_hqx(bytes(frame), 0)
    frame += [crc >> 8, crc & 0xFF]
    bits = srd._bits([0xAA] * 4 + [0x81, 0x69, 0x96, 0x7E, *srd.ccitt_whitened(frame)])
    wave = np.pad(srd.gfsk(bits, 20, 800_000, 80_000, 0), 4000).astype("c8")
    [(_, check, row)] = list(listen_fields.packets(wave, 800_000, "x3d"))
    assert check == "CRC-16" and row["type"] == "standard"
    assert row["setpoint_C"] == 21.0 and row["mode"] == "auto"
    assert row["register_high"] == 0x16 and row["register_low"] == 0x31
    assert row["measurements"] == [{"name": "setpoint_C", "unit": "°C", "value": 21.0}]
    persisted(row, "x3d")


def test_knx_dpt14_subtype_selects_measurement_name_and_unit():
    for dpt, name, unit in (
        ("14.056", "power_W", "W"),
        ("14.039", "length_m", "m"),
        ("14.019", "current_A", "A"),
        ("14.007", "angle_deg", "°"),
        ("14.006", "angle_rad", "rad"),
        ("14.031", "energy_J", "J"),
        ("14.032", "force_N", "N"),
        ("14.033", "frequency_Hz", "Hz"),
        ("14.051", "mass_kg", "kg"),
    ):
        row = listen_knx.link(_knx_link(bytes.fromhex("41480000")), dpt=dpt)
        assert row["dpt"] == dpt and row["value"] == 12.5 and row["float_value"] == 12.5
        assert row[name] == 12.5
        assert row["measurements"] == [{"name": name, "unit": unit, "value": 12.5}]
        persisted(row, "knx-rf")
    for dpt in ("14", "14.xxx", "14.999"):
        row = listen_knx.link(_knx_link(bytes.fromhex("41480000")), dpt=dpt)
        assert row["dpt"] == dpt and row["value"] == 12.5
        assert row["measurements"] == [{"name": "value", "unit": "1", "value": 12.5}]
        persisted(row, "knx-rf")


def test_knx_dpt11_date_century_rollover_and_range():
    for payload, expected in (
        ("01015a", "1990-01-01"),
        ("1f0c63", "1999-12-31"),
        ("010100", "2000-01-01"),
        ("1f0c59", "2089-12-31"),
    ):
        row = listen_knx.link(_knx_link(bytes.fromhex(payload)), dpt="11.001")
        assert row["dpt"] == "11.001" and row["date"] == expected
        persisted(row, "knx-rf")
    row = listen_knx.link(_knx_link(bytes.fromhex("010164")), dpt="11.001")
    assert row["raw_int"] == int.from_bytes(bytes.fromhex("010164"), "big")
    assert not {"dpt", "date"} & row.keys()


def test_knx_group_value_requires_explicit_dpt():
    row = listen_knx.link(_knx_link(bytes.fromhex("0C1A")))
    assert row["payload_hex"] == "0c1a" and row["frame_hex"]
    assert row["raw_int"] == 3098
    assert not {"dpt", "value", "temperature_C", "measurements"} & row.keys()
    row = listen_knx.link(_knx_link(bytes.fromhex("0C1A")), dpt="7.001")
    assert row["dpt"] == "7.001" and row["raw_int"] == 3098 and row["value"] == 3098
    assert "temperature_C" not in row and "measurements" not in row
    for apci in (0x0080, 0x0040):
        row = listen_knx.link(_knx_link(bytes.fromhex("0C1A"), apci), dpt="9.001")
        assert row["dpt"] == "9.001" and row["temperature_C"] == 21.0
        assert row["measurements"] == [{"name": "temperature_C", "unit": "°C", "value": 21.0}]
        persisted(row, "knx-rf")
    row = listen_knx.link(_knx_link(b"\x80"), dpt="5.001")
    assert row["percent"] == 50.2
    assert row["measurements"] == [{"name": "percent", "unit": "%", "value": 50.2}]
    row = listen_knx.link(_knx_link(b"\x01"), dpt="1.001")
    assert row["value"] is True
    row = listen_knx.link(_knx_link(bytes.fromhex("41480000")), dpt="14.xxx")
    assert row["value"] == 12.5


def test_knx_dpt1_compact_apci_values():
    for apci, service, value in (
        (0x0080, "GroupValueWrite", False),
        (0x0081, "GroupValueWrite", True),
        (0x0040, "GroupValueResponse", False),
        (0x0041, "GroupValueResponse", True),
    ):
        row = listen_knx.link(_knx_link(b"", apci=apci), dpt="1.001")
        assert row["apci"] == apci and row["service"] == service
        assert row["dpt"] == "1.001" and row["raw_int"] == int(value)
        assert row["value"] is value and row["switch"] is value
        assert row["state"] == ("on" if value else "off")
        persisted(row, "knx-rf")
    row = listen_knx.link(_knx_link(b"", apci=0x0081))
    assert row["apci_name"] == "GroupValueWrite" and row["service"] == "GroupValueWrite"
    assert not {"dpt", "value", "switch", "state", "raw_int", "measurements"} & row.keys()


@pytest.mark.parametrize(
    ("dpt", "payload", "text"),
    [
        ("16.000", b"Lounge" + bytes(8), "Lounge"),
        ("16.001", b"Caf\xe9" + bytes(10), "Caf\u00e9"),
    ],
)
def test_knx_dpt16_fixed_width_padded_string(dpt, payload, text):
    row = listen_knx.link(_knx_link(payload), dpt=dpt)
    assert row["text"] == text and row["dpt"] == dpt
    assert row["raw_int"] == int.from_bytes(payload, "big")
    persisted(row, "knx-rf")
    row = listen_knx.link(_knx_link(payload), dpt="16.xxx")
    assert "text" not in row and row["raw_int"] == int.from_bytes(payload, "big")


def _x3d_frame(flags1, flags2, *, payload=b""):
    header = [0xC3, 0x17, 0x5A, 0x34, flags1, flags2, 0x00, 0x34, 0x12, 0x00, 0x00]
    frame = [0, 0xFF, 0x01, 0x00, (0x20 if not payload else 0) | len(header), *header, *payload]
    frame[0] = len(frame) + 2
    crc = crc_hqx(bytes(frame), 0)
    frame += [crc >> 8, crc & 0xFF]
    return frame


def _x3d_wave(frame):
    bits = srd._bits([0xAA] * 4 + [0x81, 0x69, 0x96, 0x7E, *srd.ccitt_whitened(frame)])
    return np.pad(srd.gfsk(bits, 20, 800_000, 80_000, 0), 4000).astype("c8")


@pytest.mark.parametrize(
    ("flags1", "flags2", "opened"),
    [(0x01, 0x41, True), (0x41, 0x01, False)],
)
def test_x3d_window_status_reads_second_header_flag(flags1, flags2, opened):
    wave = _x3d_wave(_x3d_frame(flags1, flags2))
    [(_, check, row)] = list(listen_fields.packets(wave, 800_000, "x3d"))
    assert check == "CRC-16" and row["type"] == "sensor"
    assert row["wnd_stat"] == ("Opened" if opened else "Closed")
    assert row["window_open"] is opened
    assert row["shutter"] == ("open" if opened else "closed")
    persisted(row, "x3d")


def test_x3d_window_status_persisted_to_store(tmp_path):
    from airsweeper import listen_store

    wave = _x3d_wave(_x3d_frame(0x01, 0x41))
    rows = [
        {
            "utc": "2026-01-01T00:00:00.000000Z",
            "frequency_hz": 868_950_000,
            "mode": "x3d",
            "sample_offset": round(delay * 800_000),
            "decoder": "listen_test",
            "decoder_version": "1",
            "passed": bool(check),
            "check": check,
            "decoded": row,
        }
        for delay, check, row in listen_fields.packets(wave, 800_000, "x3d")
    ]
    with listen_store.run(tmp_path / "x3d.db", {}) as (db, run):
        listen_store.write(
            db,
            run,
            tmp_path,
            [("messages", row) for row in rows],
            {"path": str(tmp_path / "synthetic")},
        )
        [saved] = [json.loads(item) for (item,) in db.execute("SELECT fields FROM messages")]
    assert saved["decoded"]["window_open"] is True
    assert saved["decoded"]["wnd_stat"] == "Opened"


def test_zwave_luminance_scale_selects_measurement_and_unit():
    for scale, head, name, unit in (
        (0, 0x01, "luminance_pct", "%"),
        (1, 0x09, "illuminance_lux", "lx"),
    ):
        body = [0x31, 0x05, 0x03, head, 0x32]
        frame = srd.zwave_frame([1, 2, 3, 4], 1, body, "R2")
        wave = np.pad(zwave_wave(frame), 4000)
        [(_, check, row)] = list(listen_home.read(wave, 400000, "zwave"))
        assert check == "XOR-8" and row["sensor_type"] == 3 and row["scale"] == scale
        assert row["measurements"] == [{"name": name, "unit": unit, "value": 50}]
        assert row[name] == 50
        persisted(row, "zwave")


@pytest.mark.parametrize(
    ("sensor_type", "scale", "name", "unit"),
    [
        (4, 0, "power_W", "W"),
        (4, 1, "power_btu_h", "Btu/h"),
        (5, 0, "humidity_pct", "%"),
        (5, 1, "humidity_g_m3", "g/m³"),
        (6, 1, "velocity_mph", "Mph"),
        (8, 0, "pressure_kPa", "kPa"),
        (8, 1, "pressure_inHg", "inHg"),
        (9, 1, "pressure_inHg", "inHg"),
        (11, 1, "dew_point_F", "°F"),
        (12, 1, "rain_rate_in_h", "in/h"),
        (13, 1, "tide_level_ft", "ft"),
        (14, 1, "weight_lb", "lb"),
        (15, 0, "voltage_V", "V"),
        (15, 1, "voltage_mV", "mV"),
        (16, 0, "current_A", "A"),
        (16, 1, "current_mA", "mA"),
        (18, 1, "air_flow_cfm", "cfm"),
        (19, 1, "tank_capacity_m3", "m³"),
        (19, 2, "tank_capacity_gal", "gallon"),
        (20, 0, "distance_m", "m"),
        (20, 1, "distance_cm", "cm"),
        (20, 2, "distance_ft", "ft"),
        (21, 1, "angle_position_deg_n", "°N"),
        (21, 2, "angle_position_deg_s", "°S"),
        (22, 1, "rotation_Hz", "Hz"),
        (23, 1, "water_temperature_F", "°F"),
        (24, 1, "soil_temperature_F", "°F"),
        (30, 1, "loudness_dBA", "dBA"),
        (31, 1, "moisture_m3_m3", "m³/m³"),
        (31, 2, "moisture_kOhm", "kΩ"),
        (31, 3, "moisture_aw", "aw"),
        (32, 1, "frequency_kHz", "kHz"),
        (34, 1, "target_temperature_F", "°F"),
        (37, 1, "radon_pCi_l", "pCi/l"),
        (45, 1, "blood_pressure_diastolic", "mmHg"),
    ],
)
def test_zwave_sensor_scale_selects_measurement_and_unit(sensor_type, scale, name, unit):
    head = (scale << 3) | 0x01
    body = [0x31, 0x05, sensor_type, head, 0x32]
    frame = srd.zwave_frame([1, 2, 3, 4], 1, body, "R2")
    wave = np.pad(zwave_wave(frame), 4000)
    [(_, check, row)] = list(listen_home.read(wave, 400000, "zwave"))
    assert check == "XOR-8" and row["sensor_type"] == sensor_type and row["scale"] == scale
    assert row["measurements"] == [{"name": name, "unit": unit, "value": 50}]
    assert row[name] == 50
    persisted(row, "zwave")


@pytest.mark.parametrize(
    ("sensor_type", "name", "unit"),
    [
        (26, "seismic_magnitude", "1"),
        (27, "ultraviolet", "1"),
        (30, "loudness", "dB"),
        (35, "pm25", "µg/m³"),
    ],
)
def test_zwave_sensor_multilevel_wire_type_names(sensor_type, name, unit):
    body = [0x31, 0x05, sensor_type, 0x01, 0x32]
    frame = srd.zwave_frame([1, 2, 3, 4], 1, body, "R2")
    wave = np.pad(zwave_wave(frame), 4000)
    [(_, check, row)] = list(listen_home.read(wave, 400000, "zwave"))
    assert check == "XOR-8" and row["sensor_type"] == sensor_type
    assert row["sensor_type_name"] == name and row[name] == 50
    assert row["measurements"] == [{"name": name, "unit": unit, "value": 50}]
    persisted(row, "zwave")


def _knx_wave(tail):
    length = 9 + len(tail)
    first = [length, 0x44, 0xFF, 3, 1, 2, 3, 4, 5, 6]
    frame = first + srd._mbus_crc(first)
    for start in range(0, len(tail), 16):
        block = list(tail[start : start + 16])
        frame += block + srd._mbus_crc(block)
    data = srd._bits(frame)
    bits = np.concatenate(
        [
            srd._text("01" * 20 + "000111011010010110"),
            np.stack([1 - data, data], axis=1).ravel(),
            srd._text("0101"),
        ]
    )
    return srd.gfsk(bits, 16, 32768 * 16, 50000, 0)


@pytest.mark.parametrize(
    ("tail", "dpt", "expected"),
    [
        (bytes.fromhex("94 1234 5678 60 0081"), "1.001", {"value": True, "state": "on"}),
        (bytes.fromhex("94 1234 5678 60 0040"), "1.001", {"value": False, "state": "off"}),
        (
            bytes.fromhex("94 1234 5678 60 0080") + b"Lounge" + bytes(8),
            "16.000",
            {"text": "Lounge"},
        ),
    ],
)
def test_knx_typed_dpt_persisted_to_store(tmp_path, tail, dpt, expected):
    from airsweeper import listen_store

    wave = _knx_wave(tail)
    rows = [
        {
            "utc": "2026-01-01T00:00:00.000000Z",
            "frequency_hz": 868_300_000,
            "mode": "knx-rf",
            "sample_offset": round(delay * 524288),
            "decoder": "listen_test",
            "decoder_version": "1",
            "passed": bool(check),
            "check": check,
            "decoded": row,
        }
        for delay, check, row in listen_fields.packets(wave, 524288, "knx-rf", dpt=dpt)
    ]
    with listen_store.run(tmp_path / f"knx-{dpt}.db", {}) as (db, run):
        listen_store.write(
            db,
            run,
            tmp_path,
            [("messages", row) for row in rows],
            {"path": str(tmp_path / "synthetic")},
        )
        [saved] = [json.loads(item) for (item,) in db.execute("SELECT fields FROM messages")]
    decoded = saved["decoded"]
    assert decoded["dpt"] == dpt and decoded["frame_hex"]
    for key, value in expected.items():
        assert decoded[key] == value


def test_clear_protocol_semantics_persisted_to_store(tmp_path):
    from airsweeper import listen_store

    def save(mode, wave, rate, hz):
        rows = [
            {
                "utc": "2026-01-01T00:00:00.000000Z",
                "frequency_hz": hz,
                "mode": mode,
                "sample_offset": round(delay * rate),
                "decoder": "listen_test",
                "decoder_version": "1",
                "passed": bool(check),
                "check": check,
                "decoded": row,
            }
            for delay, check, row in listen_fields.packets(wave, rate, mode)
        ]
        with listen_store.run(tmp_path / f"{mode}.db", {}) as (db, run):
            listen_store.write(
                db,
                run,
                tmp_path,
                [("messages", row) for row in rows],
                {"path": str(tmp_path / "synthetic")},
            )
            saved = [json.loads(item) for (item,) in db.execute("SELECT fields FROM messages")]
        assert saved
        return saved[0]

    knx = save(
        "knx-rf",
        np.pad(srd.knx(block=bytes.fromhex("94 1234 5678 60 0080 0c1a")), 6000),
        524288,
        868_300_000,
    )
    assert knx["decoded"]["raw_int"] == 3098 and knx["decoded"]["frame_hex"]
    assert "measurements" not in knx

    bits_value = (
        (600 << 62)
        | (100 << 54)
        | (1000 << 37)
        | (1 << 35)
        | (700 << 25)
        | (500 << 15)
        | (500 << 5)
        | (1 << 4)
    )
    vld = bytes([0xD2, *bits_value.to_bytes(9, "big"), 1, 2, 3, 4, 0x80])
    enocean = save(
        "enocean",
        np.pad(erp1_wave(vld), 4000),
        500000,
        868_300_000,
    )
    assert enocean["decoded"]["data_hex"] and enocean["decoded"]["frame_hex"]
    assert "measurements" not in enocean

    zwave = save(
        "zwave",
        np.pad(
            zwave_wave(srd.zwave_frame([1, 2, 3, 4], 1, [0x31, 0x05, 0x03, 0x01, 0x32], "R2")), 4000
        ),
        400000,
        868_400_000,
    )
    assert zwave["measurements"] == [{"name": "luminance_pct", "unit": "%", "value": 50}]


def _ot_frame(data_id, raw_value, kind=4):
    head = (kind & 7) << 4
    body = bytearray([0, head, data_id, raw_value >> 8, raw_value & 0xFF])
    if int.from_bytes(body[1:], "big").bit_count() % 2:
        body[1] |= 0x80
    return _ram_frame("3220", bytes(body))


def test_ramses_3220_opentherm_unavailable_1980_filtered_for_nonzero_ids():
    # Exact checksum-valid probe from review: data_id 25 with unavailable marker 0x1980.
    probe = listen_home.parse_frame(bytes.fromhex("34000002322005004019198081"))
    assert probe is not None
    assert probe["telemetry"] == {"opentherm": {"index": 0, "message_type": 4, "data_id": 25}}
    assert probe["measurements"] == []

    # 0x1980 must be suppressed across all nonzero OpenTherm IDs, while 0x47AB remains filtered.
    for data_id in (1, 14, 15, 17, 18, 19, 25, 26, 27, 28, 33, 56, 57, 116):
        row = listen_home.parse_frame(_ot_frame(data_id, 0x1980))
        assert row is not None
        assert row["telemetry"] == {
            "opentherm": {"index": 0, "message_type": 4, "data_id": data_id}
        }
        assert row["measurements"] == []
    for data_id in (18, 19, 25, 26, 27, 28):
        row = listen_home.parse_frame(_ot_frame(data_id, 0x47AB))
        assert row is not None and row["measurements"] == []

    # Valid nonzero OpenTherm IDs still decode normally.
    valid_boiler = listen_home.parse_frame(_ot_frame(25, 0x2A80))
    assert valid_boiler is not None
    assert valid_boiler["measurements"] == [
        {"name": "boiler_temperature_C", "unit": "°C", "value": 42.5}
    ]
    valid_cap = listen_home.parse_frame(_ot_frame(15, 0x180A))
    assert valid_cap is not None
    assert valid_cap["telemetry"]["max_boiler_capacity_kw"] == 24
    assert valid_cap["telemetry"]["min_modulation_pct"] == 10
    valid_counter = listen_home.parse_frame(_ot_frame(116, 300))
    assert valid_counter is not None
    assert valid_counter["measurements"] == [
        {"name": "burner_starts", "unit": "count", "value": 300}
    ]

    # OpenTherm ID 0 (status flags) carrying 0x1980 still decodes normally.
    status = listen_home.parse_frame(_ot_frame(0, 0x1980))
    assert status is not None
    assert status["telemetry"]["opentherm_status"]["master"] == 0x19
    assert status["telemetry"]["opentherm_status"]["slave"] == 0x80
    assert status["telemetry"]["opentherm_status"]["ch_enable"] is True
    assert status["telemetry"]["opentherm_status"]["otc_active"] is True
    assert status["telemetry"]["opentherm_status"]["ch2_enable"] is True


def test_ramses_unavailable_setpoints_and_31da_percent_sentinels():
    for opcode, payload in (
        ("0004", "017fff"),
        ("2349", "007eff00"),
        ("2389", "0031ff"),
    ):
        row = listen_home.parse_frame(_ram_frame(opcode, bytes.fromhex(payload)))
        assert row is not None
        assert row["telemetry"]["setpoint"] is None
        assert row["measurements"] == []

    body = bytearray(29)
    body[1:3] = b"\xef\x00"
    body[5] = 0xFF
    body[6] = 0xEF
    body[17] = 0xEF
    body[19] = 0xEF
    body[20] = 0xEF
    body[23] = 0xFF
    body[24] = 0xFF
    row = listen_home.parse_frame(_ram_frame("31DA", bytes(body)))
    assert row is not None
    telemetry = row["telemetry"]
    for key in (
        "air_quality",
        "indoor_humidity",
        "outdoor_humidity",
        "bypass_position",
        "exhaust_fan_speed",
        "supply_fan_speed",
        "post_heat",
        "pre_heat",
    ):
        assert telemetry[key] is None
    assert not any(
        m["name"]
        in {
            "air_quality_pct",
            "indoor_humidity_pct",
            "outdoor_humidity_pct",
            "bypass_position_pct",
            "exhaust_fan_pct",
            "supply_fan_pct",
            "post_heat_pct",
            "pre_heat_pct",
        }
        for m in row["measurements"]
    )


def test_x3d_register_negative_outdoor_temperature():
    header = [0xC3, 0x17, 0x5A, 0x00, 0x00, 0x00, 0x00, 0x34, 0x12, 0x00, 0x00]
    body = [0x01, 0x02, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x15, 0x21, 0x00, 0x00]
    raw = list((-525).to_bytes(2, "little", signed=True))
    frame = [0, 0xFF, 0x01, 0x01, len(header), *header, *body, *raw]
    frame[0] = len(frame) + 2
    crc = crc_hqx(bytes(frame), 0)
    frame += [crc >> 8, crc & 0xFF]
    wave = _x3d_wave(frame)
    [(_, check, row)] = list(listen_fields.packets(wave, 800_000, "x3d"))
    assert check == "CRC-16"
    assert row["outdoor_temperature_C"] == -5.25
    assert row["measurements"] == [{"name": "outdoor_temperature_C", "unit": "°C", "value": -5.25}]
    persisted(row, "x3d")


def test_knx_dpt11_rejects_impossible_calendar_date():
    # 31 February 2024 is not a valid calendar date.
    row = listen_knx.link(_knx_link(bytes.fromhex("1f0218")), dpt="11.001")
    assert row is not None and "date" not in row and "dpt" not in row


def test_enocean_d2_14_41_ignores_error_sentinels():
    bits_value = (
        (1023 << 62)
        | (255 << 54)
        | (131071 << 37)
        | (3 << 35)
        | (1023 << 25)
        | (1023 << 15)
        | (1023 << 5)
        | (0 << 4)
    )
    vld = bytes([0xD2, *bits_value.to_bytes(9, "big"), 1, 2, 3, 4, 0x80])
    wave = np.pad(erp1_wave(vld), 4000)
    [(_, check, row)] = list(
        listen_fields.packets(wave, 500000, "enocean", eep_context={"01020304": "D2-14-41"})
    )
    assert check == "ERP1 CRC-8" and row["eep"] == "D2-14-41"
    assert row["contact"] == "open"
    assert "measurements" not in row
    assert (
        not {
            "temperature_C",
            "humidity_pct",
            "illumination_lx",
            "acceleration_x_g",
            "acceleration_y_g",
            "acceleration_z_g",
        }
        & row.keys()
    )


def test_zwave_battery_ignores_reserved_values_and_bidcos_failed_default_aes_redacts():
    # Reserved Z-Wave Battery Report value (0x80) must not become a 128% reading.
    frame = srd.zwave_frame([1, 2, 3, 4], 1, [0x80, 0x03, 0x80], "R2")
    wave = np.pad(zwave_wave(frame), 4000)
    [(_, check, row)] = list(listen_home.read(wave, 400000, "zwave"))
    assert check == "XOR-8" and "battery_pct" not in row and "measurements" not in row

    # BidCoS AES response claiming key_idx=0 that fails default-key verification withholds ciphertext.
    device, ccu = bytes.fromhex("112233"), bytes.fromhex("aabbcc")
    original = bytes([9, 0x20, 0x40]) + ccu + device + bytes([0x01, 0x02])
    challenge = bytes.fromhex("010203040506")
    challenge_frame = bytes([9, 0x20, 0x02]) + device + ccu + bytes([0x04]) + challenge + b"\x00"
    bad_response = bytes([9, 0x20, 0x03]) + ccu + device + bytes(range(16))
    waves = [np.pad(bidcos_wave(f), 4000) for f in (original, challenge_frame, bad_response)]
    rows = list(listen_srd.read(np.concatenate(waves), 240000, "e9ca"))
    resp = rows[2][2]
    assert resp["aes_verified"] is False
    assert resp["encrypted"] is True and resp["header_only"] is True
    assert not {"frame_hex", "body_hex", "decoded_hex", "raw_hex", "payload_hex"} & resp.keys()
