import json
import sqlite3
from contextlib import closing

import numpy as np
import pytest

from airsweeper import listen_devices, listen_fields, listen_metadata, listen_meters
from airsweeper.synth import scene, srd, telemetry


@pytest.mark.parametrize("mode", listen_meters.MODES)
def test_meters(mode):
    rng = np.random.default_rng(41)
    if mode == "knx-rf":
        x = np.pad(srd.knx(), 6000)
        rate = 16 * 32768
    elif mode == "wize-ld1200":
        x = np.pad(telemetry.wize(rng), (6000, 6000))
        rate = 48000
    else:
        gen = (
            srd.zigbee(checked=True)
            if mode == "zigbee-subghz"
            else next(g for g in srd.GENERATORS if g.type == mode)
        )
        x = gen.make(rng, 1)
        rate = int(gen.rate_hz)
    noise = 0.0001 * (rng.normal(size=len(x)) + 1j * rng.normal(size=len(x)))

    def run(y):
        return list(listen_meters.read(y, rate, mode))

    assert run(x + noise)
    assert not run(noise)
    assert not run(x * np.exp(2j * np.pi * 0.45 * np.arange(len(x))) + noise)


@pytest.mark.parametrize("rate", [48000, 50000])
def test_wize_adjacent_carrier(rate):
    rng = np.random.default_rng(41)
    iq = scene.mix([], 0, rate, 4, rng)
    good = scene.resample(telemetry.wize(rng), 48000, rate)
    bad = scene.resample(telemetry.wize(rng, fault="crc"), 48000, rate)
    # Repeat the first packet across a window boundary. A preceding 50 ms
    # carrier on a neighbouring channel makes the wide envelope too long.
    for start, frame in [(0.2, good), (1.8, good), (3.1, bad)]:
        i = round(start * rate)
        iq[i : i + len(frame)] += frame
        if start > 1:
            n = rate // 20
            iq[i - n : i] += np.exp(2j * np.pi * 9000 * np.arange(n) / rate)

    for reader in (listen_fields, listen_devices):
        rows = list(reader.packets(iq, rate, "wize-ld1200"))
        assert [row[0] for row in rows] == pytest.approx([0.2, 1.8], abs=0.002)
        assert all(row[1] == "LDPC and CRC-8" for row in rows)
        assert rows[0][2]["frame_hex"] == rows[1][2]["frame_hex"]


@pytest.mark.parametrize("layout", ["A", "B"])
def test_security_and_truncation(layout):
    b = bytearray(srd.mbus_frame(np.random.default_rng(4), layout))
    item = listen_meters.meter(bytes(b), layout)
    assert (
        item and item["security_mode"] == 5 and "frame_hex" not in item and "body_hex" not in item
    )
    b[-1] ^= 1
    partial = listen_meters.meter(bytes(b), layout)
    if layout == "A":
        assert partial and not partial["complete"] and len(partial["frame_hex"]) == 24
    else:
        assert partial is None
    b[1] ^= 1
    assert listen_meters.meter(bytes(b), layout) is None


def _wmbus_iq(monkeypatch, body):
    rng = np.random.default_rng(7)
    head = srd.mbus_frame(rng, "B")[1:10]
    wire = srd.mbus_format_b(head + body)
    monkeypatch.setattr(srd, "mbus_frame", lambda rng, layout: wire)
    chips = srd.mbus_chips(rng, "C", "B")
    return np.pad(srd.gfsk(chips, 5, 500000, 45000, 0.5), 3000)


def test_clear_variable_telemetry(monkeypatch):
    # EN 13757-3: HCA units, FB MWh, FD voltage, CP16 leap day and LVAR model.
    body = bytes.fromhex("78 02 6e 7b00 02 fb00 0c00 02 fd49 e600 02 6c 1d32 0d fd0c 05 444f4d2d58")
    [(_, _, item, *_)] = listen_fields.packets(_wmbus_iq(monkeypatch, list(body)), 500000, "wmbus")
    assert item["measurements"] == [
        {"name": "heat_cost_allocation_1", "unit": "HCA", "value": 123},
        {"name": "energy_2", "unit": "MWh", "value": pytest.approx(1.2)},
        {"name": "voltage_3", "unit": "V", "value": 230},
    ], "clear W-MBus extensions were not decoded"
    assert item["records"][3]["date"] == "2024-02-29"
    assert item["records"][4]["model"] == "X-MOD"
    assert item["manufacturer_code"] == "TST" and item["medium_name"] == "water"


def test_wmbus_vife_units(monkeypatch):
    # Three litres with a VIFE, a plain temperature and an unfinished extension.
    iq = _wmbus_iq(monkeypatch, [0x78, 2, 0x93, 0x3B, 3, 0, 1, 0x5B, 254, 2, 0x93, 0xBB])
    [(_, _, item, *_)] = listen_fields.packets(iq, 500000, "wmbus")
    assert [r["vif"] for r in item["records"]] == ["933b", "5b"]
    assert item["measurements"] == [
        {"name": "volume_1", "unit": "m³", "value": 0.003},
        {"name": "flow_temperature_2", "unit": "°C", "value": -2},
    ]


@pytest.mark.parametrize("extension", ["7d", "22", "bb22", "fd3b", "7f"])
def test_wmbus_vife_modifiers_stay_raw(monkeypatch, extension):
    # M-Bus §8.4.5: a factor of 1000, per hour, chains and manufacturer data.
    body = [0x78, 2, 0x93, *bytes.fromhex(extension), 3, 0, 2, 0x93, 0x3C, 5, 0]
    [(_, _, item, *_)] = listen_fields.packets(_wmbus_iq(monkeypatch, body), 500000, "wmbus")
    first, following = item["records"]
    assert first["vif"] == "93" + extension and first["data_hex"] == "0300"
    assert following["vif"] == "933c"
    assert item["measurements"] == [{"name": "volume_2", "unit": "m³", "value": 0.005}]


@pytest.mark.parametrize("ci", [0x8C, 0x8D, 0x8E, 0x8F, 0x90, 0x7A])
def test_wmbus_header_formats(monkeypatch, ci):
    iq = _wmbus_iq(monkeypatch, [ci, 0, 0, 0, 0, 2, 0x13, 3, 0])
    frames = list(listen_meters.frames(iq, 500000, "wmbus"))
    [(_, _, item)] = listen_meters.read(iq, 500000, "wmbus")
    assert item["ci"] == ci and item["complete"]
    rows = list(listen_fields.packets(iq, 500000, "wmbus"))
    if ci == 0x7A:
        assert frames and all(frame.encrypted is False for _, frame, _ in frames)
        assert rows[0][2]["body_hex"] == "02130300"
        assert rows[0][2]["measurements"][0]["value"] == 0.003
    else:
        assert item.get("protected") is True
        assert not {"body_hex", "frame_hex", "records", "measurements"}.intersection(item)
        assert frames and all(frame.encrypted is True for _, frame, _ in frames)
        [row] = rows
        header = row[2]
        assert header.get("protected") is True and header["ci"] == ci and header["complete"]
        assert not {"body_hex", "frame_hex", "records", "measurements"}.intersection(header)


def _clear_wire(body, layout="B"):
    link = list(bytes.fromhex("44 7452 00000001 01 07"))
    if layout == "B":
        return bytes(srd.mbus_format_b(link + list(body)))
    first = [len(link) + len(body), *link]
    blocks = [body[i : i + 16] for i in range(0, len(body), 16)]
    return bytes(first + srd._mbus_crc(first)) + b"".join(
        block + bytes(srd._mbus_crc(list(block))) for block in blocks
    )


@pytest.mark.parametrize("layout", ["A", "B"])
def test_meter_wire_replay_rechecks_complete_crc(layout):
    body = bytes.fromhex("78 c2 31 13 0300 04 6d 3b171d32 0d 13 d2 1200 0d 13 e2 e803 02 fd")
    wire = _clear_wire(body, layout)
    actual = listen_meters.parse_frame(wire)
    assert actual and actual == listen_meters.parse_frame(wire)
    assert [item["name"] for item in actual["measurements"]] == ["volume_1", "volume_3", "volume_4"]
    assert [item["value"] for item in actual["measurements"]] == pytest.approx([0.003, -0.012, 1])
    assert actual["records"][0]["storage"] == 3 and actual["records"][0]["tariff"] == 3
    assert actual["records"][1]["date_time"] == "2024-02-29T23:59"
    assert len(actual["records"]) == 4  # Unfinished VIFE is not a record.
    for bad in (wire[:-1], wire + b"\0", wire[:-1] + bytes([wire[-1] ^ 1])):
        assert listen_meters.parse_frame(bad) is None


@pytest.mark.parametrize("ci", [0x73, 0x7B])
def test_compact_transport_has_no_inferred_readings(ci):
    stub = bytes.fromhex("00000001 7452 0107") if ci == 0x73 else b""
    head = bytes([ci]) + stub + b"\x01\0\0"
    body = bytes.fromhex("00 3412 7856 02130300")
    clear = listen_meters.parse_frame(_clear_wire(head + body))
    assert clear and clear["compact"] == {"format_signature": 0x1234, "data_crc": 0x5678}
    assert "measurements" not in clear and "records" not in clear
    if stub:
        assert clear["device_manufacturer_code"] == "TST" and clear["device_medium_name"] == "water"
    hidden = listen_meters.parse_frame(_clear_wire(head + b"\x05" + body[1:]))
    assert hidden and hidden["security_mode"] == 5
    assert not {"frame_hex", "body_hex", "compact", "measurements"}.intersection(hidden)


@pytest.mark.parametrize(
    ("ci", "mode", "length"),
    [(0x8C, "wmbus", 2), (0x8D, "mbus-2400", 8), (0x8E, "mbus-n-b", 10), (0x20, "mbus-n-b", 8)],
)
def test_meter_wire_replay_leaves_ambiguous_payloads_opaque(ci, mode, length):
    body = bytes([ci, 7, 3]) + bytes(length - 2) + bytes.fromhex("78 02 13 0300")
    actual = listen_meters.parse_frame(_clear_wire(body), mode=mode)
    assert actual and actual["protected"]
    if ci != 0x20:
        assert actual["extended_link"] == {"control": 7, "access": 3}
    assert not {"frame_hex", "body_hex", "records", "measurements"}.intersection(actual)


def test_meter_signed_bcd():
    # A leading F is the minus sign. Embedded F or a non-digit is not a sign.
    data = [
        0x0A,
        0x5B,
        0x23,
        0xF1,
        0x09,
        0x5B,
        0xF4,
        0x09,
        0x5B,
        0x2F,
        0x0A,
        0x5B,
        0xAB,
        0xF1,
        0x09,
        0x5B,
        0x12,
    ]
    wire = srd.mbus_format_b([0x44, 1, 2, 3, 4, 5, 6, 7, 8, 0x78, *data])
    row = listen_meters.meter(bytes(wire), "B")
    assert [m["value"] for m in row["measurements"]] == [-123, -4, 12]
    assert len(row["records"]) == 5


@pytest.mark.parametrize("length", [51, 63])
def test_wize_device_party(length):
    class Link(np.random.Generator):
        def bytes(self, length):
            # SND-NR, invented manufacturer and address, version and medium.
            return bytes.fromhex("44 74 52 01 02 03 04 01 07") + super().bytes(length - 9)

    rng = Link(np.random.PCG64(51))
    waves = [telemetry.wize(rng, length=length) for _ in range(2)]
    waves.append(telemetry.wize(rng, length=length, fault="crc"))
    waves.append(telemetry.wize(np.random.default_rng(41), length=length))
    iq = np.concatenate([np.pad(wave, 6000) for wave in waves])
    rows = [
        listen_metadata.normalise({"decoded": row}, "wize-ld1200", "frames")
        for _, _, row, _, _ in listen_devices.packets(iq, 48000, "wize-ld1200")
    ]
    first, second, unknown = rows
    assert (
        first["parties"]
        == second["parties"]
        == [{"scheme": "wize", "role": "device", "value": "21108/04030201/1/7"}]
    )
    assert "parties" not in unknown


def _wize_ld_frame(
    payload: bytes, *, length: int = 51, fault: str = ""
) -> tuple[bytes, np.ndarray]:
    padded = payload.ljust(length, b"\x00")
    assert len(padded) == length
    raw_no_crc = bytes([length]) + padded
    crc = 0
    for byte in raw_no_crc:
        crc ^= byte
        for _ in range(8):
            crc = (crc << 1 ^ (0x87 if crc & 0x80 else 0)) & 255
    crc ^= 0xFF ^ int(fault == "crc")
    full = raw_no_crc + bytes([crc])

    class Fixed(np.random.Generator):
        def bytes(self, length):
            assert length == len(padded)
            return padded

    iq = np.pad(
        telemetry.wize(Fixed(np.random.PCG64(61)), length=length, fault=fault), (6000, 6000)
    )
    return full, iq


def test_wize_clear_l6_l7_application_data():
    # GRDF/OpenWize Wize Rev 1.2 (CI=0x20, L6Ctrl=0x30 -> VERS=1, WTS=1, KEYSEL=0 clear).
    # 1. Clear INSTPING on mbus-n-b (C=0x46, M=TST, A=04030201/1/7, CI=0x20, L6 hdr 5B, L7 4B, L6 ftr 8B).
    addr = bytes.fromhex("74 52 01 02 03 04 01 07")
    l6_hdr_ping = bytes([0x30, 0x05, 0x00, 0x2A, 0x02])  # net=5, cpt=42, app=INST(2)
    l7_ping = bytes([0x10, 0x01, 0x04, 0x08])  # ch=16, mod=1, delay=4, len=8
    l6_ftr_ping = bytes.fromhex("11223344 012c aabb")  # hash_kenc, tstamp=300, hmac
    ping_wire = bytes(
        srd.mbus_format_b(
            list(bytes([0x46]) + addr + bytes([0x20]) + l6_hdr_ping + l7_ping + l6_ftr_ping)
        )
    )
    parsed_ping = listen_meters.parse_frame(ping_wire, mode="mbus-n-b")
    assert parsed_ping is not None and not parsed_ping.get("protected")
    assert parsed_ping["frame_type"] == "inst-ping"
    assert (parsed_ping["wize_version"], parsed_ping["key_id"], parsed_ping["network_id"]) == (
        1,
        0,
        5,
    )
    assert (parsed_ping["counter"], parsed_ping["l6_app"], parsed_ping["timestamp"]) == (42, 2, 300)
    assert (
        parsed_ping["downlink_channel"],
        parsed_ping["downlink_modulation"],
        parsed_ping["ping_rx_delay"],
        parsed_ping["ping_rx_length"],
    ) == (0x10, 1, 4, 8)

    # 2. Clear INSTPONG on mbus-n-b (C=0x06, L7 9B + L6 ftr 8B with epoch & signed tx_freq_offset).
    l7_pong = bytes.fromhex("a1b2c3d4e5f6 03 64 5a")
    l6_ftr_pong = (
        (1_700_000_000).to_bytes(4, "big") + (-125).to_bytes(2, "big", signed=True) + b"\xcc\xdd"
    )
    pong_wire = bytes(
        srd.mbus_format_b(
            list(bytes([0x06]) + addr + bytes([0x20]) + l6_hdr_ping + l7_pong + l6_ftr_pong)
        )
    )
    parsed_pong = listen_meters.parse_frame(pong_wire, mode="mbus-n-b")
    assert parsed_pong is not None and not parsed_pong.get("protected")
    assert parsed_pong["frame_type"] == "inst-pong"
    assert (
        parsed_pong["concentrator_id"],
        parsed_pong["modem_id"],
        parsed_pong["rssi_upstream"],
        parsed_pong["rssi_downstream"],
    ) == ("a1b2c3d4e5f6", 3, 100, 90)
    assert (parsed_pong["epoch"], parsed_pong["tx_freq_offset"]) == (1_700_000_000, -125)

    # 3. Clear DATA on wize-ld1200 (C=0x44, CI=0x20, L6Ctrl=0x30, L6App=0x05) over IQ and parse_wize_frame.
    l6_hdr_data = bytes([0x30, 0x07, 0x01, 0x02, 0x05])
    l7_data = bytes(range(1, 29))  # 51 - 10(L2) - 5(L6h) - 8(L6f) = 28 bytes
    ld_payload = bytes([0x44]) + addr + bytes([0x20]) + l6_hdr_data + l7_data + l6_ftr_ping
    full, iq = _wize_ld_frame(ld_payload, length=51)
    direct = listen_meters.parse_wize_frame(full)
    assert (
        direct is not None and direct["frame_type"] == "data" and direct["l7_hex"] == l7_data.hex()
    )
    assert (direct["network_id"], direct["counter"], direct["l6_app"]) == (7, 258, 5)
    [(_, check, row)] = list(listen_meters.read(iq, 48000, "wize-ld1200"))
    assert check == "LDPC and CRC-8" and row["l7_hex"] == l7_data.hex()
    assert row["parties"] == [{"scheme": "wize", "role": "device", "value": "21108/04030201/1/7"}]

    # 4. Damaged CRC, encrypted Wize (KEYSEL=1), Diehl PRIOS / mbus-n-b C=0x44 CI=0x20,
    #    truncated ping near-miss, and noise.
    bad_full, bad_iq = _wize_ld_frame(ld_payload, length=51, fault="crc")
    assert listen_meters.parse_wize_frame(bad_full) is None
    assert not list(listen_meters.read(bad_iq, 48000, "wize-ld1200"))

    enc_payload = (
        bytes([0x44]) + addr + bytes([0x20, 0x31, 0x07, 0x01, 0x02, 0x05]) + l7_data + l6_ftr_ping
    )
    enc_full, _ = _wize_ld_frame(enc_payload, length=51)
    enc = listen_meters.parse_wize_frame(enc_full)
    assert enc is not None and enc["protected"] is True and enc["encrypted"] is True
    assert "l7_hex" not in enc and "frame_hex" not in enc

    # Diehl PRIOS / ambiguous mbus-n-b C=0x44 CI=0x20 stays opaque even if byte 1 is 0x30 (D14(d)).
    prios_like = bytes(
        srd.mbus_format_b(
            list(bytes([0x44]) + addr + bytes([0x20]) + l6_hdr_ping + l7_ping + l6_ftr_ping)
        )
    )
    prios = listen_meters.parse_frame(prios_like, mode="mbus-n-b")
    assert prios is not None and prios["protected"] is True and "l7_hex" not in prios

    # Near-miss: truncated INSTPING (3 bytes instead of 4) on mbus-n-b stays opaque.
    short_ping = bytes(
        srd.mbus_format_b(
            list(bytes([0x46]) + addr + bytes([0x20]) + l6_hdr_ping + l7_ping[:3] + l6_ftr_ping)
        )
    )
    short_res = listen_meters.parse_frame(short_ping, mode="mbus-n-b")
    assert (
        short_res is not None
        and short_res["protected"] is True
        and "downlink_channel" not in short_res
    )

    noise = (
        np.random.default_rng(62).standard_normal(48000)
        + 1j * np.random.default_rng(63).standard_normal(48000)
    ).astype(np.complex64)
    assert not list(listen_meters.read(noise, 48000, "wize-ld1200"))


@pytest.mark.parametrize(
    "header",
    [
        "44 0000 01020304 0107 20 31",  # Non-clear, even if the manufacturer is malformed.
        "44 7452 01020304 0107 20 21",  # Missing reserved marker.
        "44 7452 01020304 0107 20 50",  # Unsupported L6 version.
        "44 7452 01020304 0107 b4 00",  # Legacy presentation header.
        "08 7452 01020304 0107 20 30",  # Unsupported application exchange.
        "43 7452 01020304 0107 20 30",  # Could carry administrative content.
        "47 7452 01020304 0107 20 30",  # Unknown C field with a Wize CI.
        "46 7452 01020304 0107 20 30",  # Zero bytes are not documented LD install padding.
    ],
)
def test_wize_ld_unrecognised_envelopes_stay_opaque(header):
    fields = bytes.fromhex(header + " 05 002a 02 10010408").ljust(43, b"\0")
    raw, _ = _wize_ld_frame(fields + bytes(8))
    result = listen_meters.parse_wize_frame(raw)
    assert result is not None and result["protected"] is True
    assert (
        not {"frame_hex", "body_hex", "l7_hex", "downlink_channel", "measurements"} & result.keys()
    )


@pytest.mark.parametrize(
    "payload",
    [
        "46 7452 01020304 0107 20 31 05 002a 02 10010408",  # Non-clear.
        "46 0000 01020304 0107 20 30 05 002a 02 10010408",  # Invalid manufacturer.
        "46 7452 01020304 0107 20 30 05 002a 04 10010408",  # Wrong application marker.
        "46 7452 01020304 0107 20 30 05 002a 02 1001040800",  # Extra byte.
        "44 7452 01020304 0107 20 30 05 002a 02 10010408",  # Ambiguous Mode N data.
    ],
)
def test_wize_mode_n_near_misses_stay_opaque(payload):
    raw = bytes(srd.mbus_format_b(list(bytes.fromhex(payload) + bytes(8))))
    result = listen_meters.parse_frame(raw, mode="mbus-n-b")
    assert result is not None and result["protected"] is True
    assert (
        not {"frame_hex", "body_hex", "l7_hex", "downlink_channel", "measurements"} & result.keys()
    )
    for bad in (raw[:-1], raw + b"\0", raw[:-1] + bytes([raw[-1] ^ 1])):
        assert listen_meters.parse_frame(bad, mode="mbus-n-b") is None


@pytest.mark.parametrize("mode", ["mbus-n-b", "wize-ld1200"])
def test_wize_private_listen_retains_clear_recoverable_frame(tmp_path, mode):
    from airsweeper import cli

    footer = bytes.fromhex("11223344 012c aabb")
    if mode == "mbus-n-b":
        header = bytes.fromhex("46 7452 01020304 0107 20 30 05 002a 02 10010408")
        clear = bytes(srd.mbus_format_b(list(header + footer)))
        private = bytes(srd.mbus_format_b(list(header[:10] + b"\x31" + header[11:] + footer)))

        def wave(frame):
            bits = np.unpackbits(np.frombuffer(b"\x55" * 5 + b"\xf6\x72" + frame, dtype="u1"))
            return np.pad(srd.gfsk(bits, 20, 48000, 2400, 0), 6000)

        a, b = wave(clear), wave(private)
        replay = listen_meters.parse_frame
        kwargs = {"mode": mode}
        check = "EN 13757 CRC-16"
        field, expected = "downlink_channel", 16
    else:
        header = bytes.fromhex("54 7452 01020304 0107 20 30 07 0102 05")
        l7 = bytes(range(1, 29))
        clear, a = _wize_ld_frame(header + l7 + footer)
        _, b = _wize_ld_frame(header[:10] + b"\x31" + header[11:] + l7 + footer)
        replay = listen_meters.parse_wize_frame
        kwargs = {}
        check = "LDPC and CRC-8"
        field, expected = "l7_hex", l7.hex()
    iq = np.concatenate((a, b)).astype("c8")
    scene.write_scene(tmp_path / "recordings", "wize", iq, 169400000, 48000)
    db = tmp_path / "store.db"
    args = [
        "listen",
        "169.4",
        "--mode",
        mode,
        "--data",
        str(tmp_path),
        "--out",
        str(tmp_path / "out"),
        "--database",
        str(db),
    ]
    assert cli.main(args) == 1 and not db.exists()
    assert cli.main([*args, "--save-data"]) == 0
    with closing(sqlite3.connect(db)) as conn:
        rows = conn.execute(
            "SELECT protocol,passed,check_kind,raw,text,fields FROM messages ORDER BY utc"
        ).fetchall()
    assert [row[:5] for row in rows] == [
        (mode, 1, check, clear, None),
        (mode, 1, check, None, None),
    ]
    row, opaque = (json.loads(item[5])["decoded"] for item in rows)
    assert opaque["protected"] is True and opaque["encrypted"] is True
    assert not {"frame_hex", "body_hex", "l7_hex", field, "measurements"} & opaque.keys()
    assert row["frame_hex"] == clear.hex() and row[field] == expected
    assert row["certainty"] == "measured" and "measurements" not in row
    assert row["parties"][0]["role"] == "device"
    saved = rows[0][3]
    parsed = replay(saved, **kwargs)
    assert parsed is not None and parsed[field] == expected
    assert parsed == replay(saved, **kwargs)
    for bad in (saved[:-1], saved + b"\0", saved[:-1] + bytes([saved[-1] ^ 1])):
        assert replay(bad, **kwargs) is None


def test_enocean_local_peak():
    # One receiver window, two very different gains. A bad copy must stay out.
    iq = np.concatenate(
        [
            np.pad(frame, 4000)
            for frame in (srd.erp1(), 0.04 * srd.erp1(legacy=True), 0.04 * srd.erp1(bad=True))
        ]
    )
    rows = list(listen_devices.packets(iq, 500000, "enocean"))
    assert [row[1] for row in rows] == ["ERP1 CRC-8", "ERP1 sum8"]
    assert [row[0] for row in rows] == pytest.approx([0.008, 0.025152], abs=0.00001)


def test_variable_data():
    # Three litres and two signed degrees below zero, followed by opaque bytes.
    b = bytes(
        srd.mbus_format_b(
            [
                0x44,
                1,
                2,
                3,
                4,
                5,
                6,
                7,
                8,
                0x78,
                0x2F,
                2,
                0x13,
                3,
                0,
                1,
                0x5B,
                254,
                15,
                2,
                0x13,
                9,
                0,
            ]
        )
    )
    item = listen_meters.meter(b, "B")
    assert item and [(m["unit"], m["value"]) for m in item["measurements"]] == [
        ("m³", 0.003),
        ("°C", -2),
    ]
    assert item["body_hex"].endswith("0f02130900")


def test_sun_mac():
    # 2015 data, compressed short addresses and a Wi-SUN unicast timing IE.
    header = bytes.fromhex("41 aa 37 34 12 02 00 06 00 05 15 01 04 11 22 33 80 3f")
    for bad in (False, True):
        wave = srd.zigbee_burst(
            np.random.default_rng(4), 35000, 0x904E, checked=True, bad=bad, mac=header + b"private"
        )
        rows = list(listen_devices.packets(np.pad(wave, 8000), 800000, "zigbee-subghz"))
        if bad:
            assert not rows
            continue
        [(_, check, row, _, _)] = rows
        assert check == "PSDU CRC-16/KERMIT"
        assert row["mac"]["sequence"] == 55
        assert row["mac"]["destination_pan"] == "1234"
        assert row["mac"]["source"] == "0006"
        assert [p["role"] for p in row["parties"]] == ["receiver", "sender"]
        assert row["wisun"] == {"frame_type": 4, "ufsi": 0x332211}
        assert row["header_hex"] == header.hex()
        assert row["frame_hex"] == (header + b"private").hex()
        assert "private" not in repr(row)


def test_sun_mac_bounds():
    from airsweeper.listen_sun import header

    # Secured legacy frame. The header stops before the encrypted content and MIC.
    h = bytes.fromhex("49 98 11 12 34 56 78 42 00 0d 01 02 03 04 03")
    frame = h + b"private" + bytes(6)
    fields = header(frame)
    assert fields["mac"]["frame_counter"] == 0x04030201
    assert fields["mac"]["security_level"] == 5
    assert fields["header_hex"] == h.hex()
    assert "frame_hex" not in fields
    assert not header(h + bytes(5))
    assert not header(bytes.fromhex("01 04 22 00 00"))
    assert not header(bytes.fromhex("01 22 22 05 15 01 00 00"))
    assert header(bytes.fromhex("02 00 03 00 00"))["mac"]["frame_type"] == "ack"


@pytest.mark.parametrize("mode", ["enocean", "knx-rf"])
def test_short_range_private(mode):
    rng = np.random.default_rng(22)
    if mode == "enocean":
        rate = 500000
        iq = srd.erp1()
        broken = srd.erp1(bad=True)
    else:
        rate = 32768 * 16
        iq = srd.knx()
        broken = srd.knx(bad=True)

    def receive(x):
        return list(listen_devices.packets(x, rate, mode))

    x = np.pad(iq, 6000)
    noise = (rng.normal(size=len(x)) + 1j * rng.normal(size=len(x))) * 0.002
    [(_, check, row, _, _)] = receive(x + noise)
    assert check and row["parties"][0]["role"] == "sender"
    if mode == "enocean":
        assert row["sender"] == "01020304" and row["rorg"] == 0xA5
        assert row["data_hex"] == "10203040" and row["status"] == 128
        [(_, check, _, _, _)] = receive(np.pad(srd.erp1(legacy=True), 6000))
        assert check == "ERP1 sum8"
    else:
        assert row["source"] == "1234" and row["destination"] == "5678"
        assert row["serial_or_domain"] == "010203040506"
        assert row["apci"] == 0x80 and row["tpci"] == 0
    assert not receive(np.pad(broken, 6000))
    assert not receive(noise)
    assert not receive(x * np.exp(2j * np.pi * 0.4 * np.arange(len(x))) + noise)
    assert not receive(rng.permutation(x))
