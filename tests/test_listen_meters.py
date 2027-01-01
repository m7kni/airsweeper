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
        assert not rows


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
