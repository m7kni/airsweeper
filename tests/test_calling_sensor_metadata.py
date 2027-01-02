"""Invented metadata through the private FM and short-range packet readers."""

import json
from datetime import UTC, datetime
from types import SimpleNamespace

import numpy as np
import pytest

from airsweeper import listen_fields, listen_metadata, listen_sensors
from airsweeper.listen import calling, tones
from airsweeper.synth import calling as call_wave
from airsweeper.synth import srd
from airsweeper.synth import tones as tone_wave
from tests.calling_frames import fleet_extended, fleet_gps, mdc_call


@pytest.fixture
def cut():
    return SimpleNamespace(start=datetime(2000, 1, 1, tzinfo=UTC), first=19200, rate=96000)


@pytest.mark.parametrize(
    "encode,mode,parties",
    [
        (call_wave.mdc, "mdc1200", {("sender", "21")}),
        (call_wave.fleet, "fleetsync", {("sender", "102/1020"), ("receiver", "102/1022")}),
    ],
)
def test_checked_calling_parties(cut, encode, mode, parties):
    unit = 21 if mode == "mdc1200" else 1020
    iq = np.concatenate([np.pad(call_wave.burst(encode(unit, bad)), 4800) for bad in (False, True)])
    [row] = calling.messages(iq, cut, 440000000)
    row = listen_metadata.normalise(row, mode, "messages")
    assert row["mode"] == mode and row["passed"] is True and row["check"]
    assert row.get("parties"), "checked calling frame has no parties"
    assert {(p["role"], p["value"]) for p in row["parties"] if p["scheme"] == mode} == parties
    assert cut.first + 9600 <= row["sample_offset"] < cut.first + 18000


@pytest.mark.parametrize("opcode", [0x35, 0x55])
def test_double_mdc_requires_both_blocks(cut, opcode):
    extra = bytes.fromhex("8015002a")

    # Cross the four-second chunk ownership boundary on the second block.
    iq = np.pad(call_wave.burst(call_wave.mdc_double(opcode, 31, extra)), (185000, 12000))
    rows = list(calling.messages(iq, cut, 440000000))
    assert len(rows) == 1, "checked double MDC frame is missing"
    [row] = rows
    assert row["passed"] is True and row["check"]
    assert row["decoded"]["opcode"] == opcode and row["decoded"]["unit"] == 31
    assert row["decoded"]["frame_bits"] == 112
    assert bytes.fromhex(row["decoded"]["frame_hex"])[7:11] == extra
    for invalid in (
        call_wave.mdc_double(opcode, 31, None),
        call_wave.mdc_double(opcode, 31, extra, damage_second=True),
    ):
        assert not list(calling.messages(call_wave.burst(invalid), cut, 440000000))


@pytest.mark.parametrize(
    ("subcode", "command"),
    [
        ("810d", "call alert"),
        ("830d", "call alert"),
        ("8015", "selective call"),
        ("8205", "selective call"),
        ("8215", "selective call"),
    ],
)
def test_double_mdc_address_roles(cut, subcode, command):
    extra = bytes.fromhex(subcode + "0033")
    iq = np.pad(call_wave.burst(mdc_call(0x35, 42, extra, argument=0x89)), 4800)
    [row] = calling.messages(iq, cut, 440000000)
    row = listen_metadata.normalise(row, "mdc1200", "messages")
    decoded = row["decoded"]
    assert row["passed"] is True
    assert decoded["command"] == command
    assert (decoded["source"], decoded["destination"]) == (51, 42)
    assert (decoded["second_opcode"], decoded["second_argument"], decoded["second_unit"]) == (
        extra[0],
        extra[1],
        51,
    )
    assert {(p["role"], p["value"]) for p in row["parties"] if p["scheme"] == "mdc1200"} == {
        ("sender", "51"),
        ("receiver", "42"),
    }


def test_double_mdc_near_miss_and_noise(cut):
    # Unsettled opcode (0x55), argument (0x80) or subcode (0xa000) must not infer parties.
    for opcode, argument, subcode in (
        (0x35, 0x80, "830d"),
        (0x55, 0x89, "830d"),
        (0x35, 0x89, "a000"),
    ):
        extra = bytes.fromhex(subcode + "0033")
        iq = np.pad(call_wave.burst(mdc_call(opcode, 42, extra, argument=argument)), 4800)
        [row] = calling.messages(iq, cut, 440000000)
        assert "parties" not in row["decoded"]
        assert "source" not in row["decoded"] and "destination" not in row["decoded"]
        opcode_byte, argument_byte = bytes.fromhex(subcode)
        assert (row["decoded"]["second_opcode"], row["decoded"]["second_argument"]) == (
            opcode_byte,
            argument_byte,
        )
        assert row["decoded"]["second_unit"] == 0x33

    # A checked double packet with the published rekey opcode is not clear calling data.
    word = mdc_call(0x35, 42, bytes.fromhex("86000000"), argument=0x89)
    assert not list(calling.messages(np.pad(call_wave.burst(word), 4800), cut, 440000000))

    rng = np.random.default_rng(71)
    noise = (rng.standard_normal(48000) + 1j * rng.standard_normal(48000)).astype(np.complex64)
    assert not list(calling.messages(noise, cut, 440000000))


def test_fleetsync_extended_fleet_status_and_text(cut):
    # Cross-fleet ANI (flags1 = 0x81)
    cross = fleet_extended(1020, flags1=0x81, from_fleet=102, to_fleet=105)
    [row] = calling.messages(np.pad(call_wave.burst(cross), 4800), cut, 440000000)
    row = listen_metadata.normalise(row, "fleetsync", "messages")
    assert row["passed"] is True and row["decoded"]["frame_bits"] == 128
    assert (row["decoded"]["fleet"], row["decoded"]["destination_fleet"]) == (102, 105)
    assert {(p["role"], p["value"]) for p in row["parties"]} == {
        ("sender", "102/1020"),
        ("receiver", "105/1022"),
    }

    # Status message with extended fleet (flags0 = status 17 << 1, flags1 = 0x41)
    status = fleet_extended(1020, flags0=17 << 1, flags1=0x41, from_fleet=102, to_fleet=106)
    [row] = calling.messages(np.pad(call_wave.burst(status), 4800), cut, 440000000)
    assert row["decoded"]["status"] == 17 and row["decoded"]["destination_fleet"] == 106

    # The longest accepted text starts just before the four-second boundary.
    payload = b"TEST MSG 1 ABCD " * 8
    text = fleet_extended(1020, flags1=0x43, text=payload)
    [row] = calling.messages(np.pad(call_wave.burst(text), (188000, 12000)), cut, 440000000)
    row = listen_metadata.normalise(row, "fleetsync", "messages")
    assert row["decoded"]["frame_bits"] == 1536
    assert row["decoded"]["text"] == payload.decode()
    assert {(p["role"], p["value"]) for p in row["parties"]} == {
        ("sender", "102/1020"),
        ("receiver", "105/1022"),
    }


def test_fleetsync_extended_damaged_near_miss_and_noise(cut):
    # Damaged second block or data block, truncated blocks, or oversized length must fail.
    for invalid in (
        fleet_extended(1020, flags1=0x81, damage_index=1),
        fleet_extended(1020, flags1=0x81, truncate=1),
        fleet_extended(1020, flags1=0x42, text=b"TEST MSG 1", damage_index=2),
        fleet_extended(1020, flags1=0x42, text=b"TEST MSG 1", truncate=1),
        fleet_extended(1020, flags1=0x42, text=b"TEST", paylen=200),
    ):
        assert not list(calling.messages(np.pad(call_wave.burst(invalid), 4800), cut, 440000000))

    # A GPS form without its eight checked blocks is truncated, not a page.
    assert not list(
        calling.messages(
            np.pad(
                call_wave.burst(fleet_extended(1020, flags0=0xF4, flags1=0x42, text=b"ABCD E")),
                4800,
            ),
            cut,
            440000000,
        )
    )
    # Non-ASCII data keeps its checked payload bytes without becoming text.
    payload = b"A\xffCD E"
    word = fleet_extended(1020, flags1=0x42, text=payload)
    [row] = calling.messages(np.pad(call_wave.burst(word), 4800), cut, 440000000)
    assert row["passed"] is True and row["decoded"]["frame_bits"] == 192
    assert row["decoded"]["payload_hex"] == payload.hex()
    assert not {"text", "status", "latitude", "longitude"} & row["decoded"].keys()

    rng = np.random.default_rng(73)
    noise = (rng.standard_normal(48000) + 1j * rng.standard_normal(48000)).astype(np.complex64)
    assert not list(calling.messages(noise, cut, 440000000))


def test_fleetsync_gps_position(cut):
    latitude = 51 + 30.5 / 60
    longitude = -(2 + 15.25 / 60)
    word = fleet_gps(1020, latitude=latitude, longitude=longitude)
    [row] = calling.messages(np.pad(call_wave.burst(word), 4800), cut, 440000000)
    row = listen_metadata.normalise(row, "fleetsync", "messages")
    decoded = row["decoded"]
    assert row["passed"] is True and row["check"] == "CRC15 and even parity"
    assert decoded["frame_bits"] == 512
    assert decoded["position_format"] == "fleetsync-gps"
    assert decoded["latitude"] == pytest.approx(latitude, abs=1e-5)
    assert decoded["longitude"] == pytest.approx(longitude, abs=1e-5)
    assert decoded["speed_kmh"] == pytest.approx(12.5, abs=0.01)
    assert decoded["course_deg"] == pytest.approx(90.5)
    assert decoded["payload_hex"]
    assert {(p["role"], p["value"]) for p in row["parties"]} == {
        ("sender", "102/1020"),
        ("receiver", "102/1022"),
    }
    damaged = fleet_gps(1020).copy()
    damaged[32 + 4 * 64 + 50] ^= 1
    assert not list(calling.messages(np.pad(call_wave.burst(damaged), 4800), cut, 440000000))


@pytest.mark.parametrize("opcode", [0x00, 0x07, 0x20, 0x22, 0x2B])
def test_mdc_single_opcode_parties(cut, opcode):
    block = call_wave._mdc_block(bytes([opcode, 0x80]) + (21).to_bytes(2))
    iq = np.pad(call_wave.burst(call_wave._mdc_symbols(block)), 4800)
    [row] = calling.messages(iq, cut, 440000000)
    assert row["passed"] is True and row["decoded"]["opcode"] == opcode
    assert {(p["role"], p["value"]) for p in row["decoded"]["parties"]} == {("sender", "21")}


@pytest.mark.parametrize("mode", ["zvei", "ccir", "eea"])
def test_variable_length_selcall_sequence(cut, mode):
    from airsweeper.synth.base import fm

    table, length = {
        "zvei": (tone_wave.ZVEI, 0.07),
        "ccir": (tone_wave.CCIR, 0.1),
        "eea": (tone_wave.EEA, 0.04),
    }[mode]
    audio = np.r_[np.zeros(2400), tone_wave._five_tone("7351973", table, length), np.zeros(4800)]
    iq = fm(audio * 2000, 48_000)
    rows = [row for row in tones.messages(iq, cut, 440_000_000) if row["mode"] == mode]
    assert [row["decoded"]["digits"] for row in rows] == ["7351973"]


def test_separated_selcall_repeat_tone_emits_once(cut):
    from airsweeper.synth.base import fm

    digits = tone_wave._five_tone("73519", tone_wave.ZVEI, 0.07)
    repeat = np.sin(
        2
        * np.pi
        * tone_wave.ZVEI[tone_wave.REPEAT]
        * np.arange(round(0.06 * tone_wave.RATE))
        / tone_wave.RATE
    )
    audio = np.r_[
        np.zeros(2400), digits, np.zeros(round(0.12 * tone_wave.RATE)), repeat, np.zeros(4800)
    ]
    iq = fm(audio * 2000, 48_000)
    rows = [row for row in tones.messages(iq, cut, 440_000_000) if row["mode"] == "zvei"]
    assert [row["decoded"]["digits"] for row in rows] == ["73519"]


@pytest.mark.parametrize("mode", ["dtmf", "zvei", "ccir", "eea"])
def test_tones_have_an_honest_message_envelope(cut, mode):
    gen = next(g for g in tone_wave.GENERATORS if g.type == mode)
    iq = gen.make(np.random.default_rng(19), 2)
    row = next(row for row in tones.messages(iq, cut, 440000000) if row["mode"] == mode)
    assert row.get("certainty") == "measured", "unchecked calling tones lack measured certainty"
    normal = listen_metadata.normalise(row, mode, "messages")
    assert normal["partial_decode"]["reason"] == "no_check"
    assert normal["passed"] is None and not normal.get("check")
    assert normal["decoded"]["digits"] == ("7351940" if mode == "dtmf" else "73519")


def test_extended_sensor_units(monkeypatch):
    # Invented rtl_433 output, injected only at the subprocess edge.
    metrics = {
        "moisture": (24, "%"),
        "uv": (4, "UV index"),
        "uvi": (5, "UV index"),
        "battery_pct": (78, "%"),
        "co2_ppm": (560, "ppm"),
        "pm2_5_ug_m3": (8, "µg/m³"),
        "depth_cm": (15, "cm"),
        "distance_cm": (42, "cm"),
        "lux": (270, "lx"),
        "consumption": (13, "count"),
        "flow_l_min": (3.5, "L/min"),
        "strike_count": (0, "count"),
    }
    report = {
        "model": "Toyota",
        "mic": "CRC",
        "id": "00000021",
        "flags": 7,
        "battery_ok": True,
        **{name: value for name, (value, _) in metrics.items()},
    }
    monkeypatch.setattr(
        listen_sensors,
        "run_program",
        lambda *a, **kw: SimpleNamespace(stdout=json.dumps(report).encode()),
    )
    [(_, check, fields)] = listen_fields.packets(np.ones(10000, "c8"), 250000, "sensor-rtl433")
    assert check
    assert fields["parties"] == [{"scheme": "rtl433/Toyota", "value": "00000021", "role": "device"}]
    observed = {m["name"]: (m["value"], m["unit"]) for m in fields["measurements"]}
    assert observed == metrics, "rtl_433 numeric fields are missing from measurements"


def _bidcos_ack(kind=2, *, bad=False):
    # AskSin++ clear ACK: counter, control, type, sender, destination, ACK code.
    raw = bytes([3, 0x80, kind, 0, 0xAA, 0x21, 0, 0xBB, 0x32, 0])
    chain = bytearray([raw[0] ^ 0x76])
    for byte in raw[1:-1]:
        chain.append(byte ^ ((chain[-1] + 0xDC) % 256))
    chain.append(raw[-1] ^ raw[1])
    return srd._e9ca_packet(bytes(chain), bad)


def test_bidcos_device_parties():
    waves = (_bidcos_ack(), _bidcos_ack(0xF3), _bidcos_ack(bad=True))
    iq = np.concatenate([np.pad(wave, 4000) for wave in waves])
    [(_, check, ack), (_, _, unknown)] = listen_fields.packets(iq, 240000, "e9ca")
    assert check == "CRC-16/CMS"
    assert ack.get("parties") == [
        {"scheme": "bidcos", "value": "00aa21", "role": "device"},
        {"scheme": "bidcos", "value": "00bb32", "role": "device"},
    ], "checked BidCoS ACK has no device parties"
    assert (ack["source"], ack["destination"]) == ("00aa21", "00bb32")
    assert "parties" not in unknown


def test_native_x3d_device_party(monkeypatch):
    monkeypatch.setattr(listen_sensors, "run_program", lambda *a, **kw: SimpleNamespace(stdout=b""))
    # The fourth byte in the device header can vary without changing the address.
    rng = np.random.default_rng(13)
    for _ in range(2):
        iq = np.pad(srd.x3d_burst(rng, (1,)), 4000)
        [(_, check, data)] = listen_fields.packets(iq, 800000, "x3d")
        assert check and data["type"] == "standard"
        assert data.get("parties") == [
            {"scheme": "rtl433/DeltaDore-X3D", "value": "5a17c3", "role": "device"}
        ], "checked native X3D frame has no device party"
