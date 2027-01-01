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
from airsweeper.synth.base import bits_of, crc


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


def _mdc_block(payload, *, bad=False):
    bits = np.unpackbits(np.frombuffer(payload, "u1"), bitorder="little")
    check = crc(bits, 0x1021, 16) ^ 0xFFFF ^ int(bad)
    word = np.r_[bits, bits_of(check, 16), np.zeros(8, "u1")]
    parity = np.convolve(word, [1, 0, 1, 0, 0, 1, 1])[:56] % 2
    return np.r_[word, parity].reshape(16, 7).T.ravel()


@pytest.mark.parametrize("opcode", [0x35, 0x55])
def test_double_mdc_requires_both_blocks(cut, opcode):
    first = _mdc_block(bytes([opcode, 0x80, 0, 31]))
    extra = bytes.fromhex("8015002a")

    def burst(tail):
        bits = np.r_[bits_of(0x07092A446F, 40), first, tail]
        return call_wave.burst(np.r_[1, bits[1:] == bits[:-1]])

    # Cross the four-second chunk ownership boundary on the second block.
    iq = np.pad(burst(_mdc_block(extra)), (185000, 12000))
    rows = list(calling.messages(iq, cut, 440000000))
    assert len(rows) == 1, "checked double MDC frame is missing"
    [row] = rows
    assert row["passed"] is True and row["check"]
    assert row["decoded"]["opcode"] == opcode and row["decoded"]["unit"] == 31
    assert row["decoded"]["frame_bits"] == 112
    assert bytes.fromhex(row["decoded"]["frame_hex"])[7:11] == extra
    for tail in ([], _mdc_block(extra, bad=True)):
        assert not list(calling.messages(burst(tail), cut, 440000000))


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
