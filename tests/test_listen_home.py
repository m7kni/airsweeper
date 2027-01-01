import shutil

import numpy as np
import pytest

from airsweeper import listen_home
from airsweeper.synth.srd import GENERATORS, ramses


@pytest.mark.parametrize("mode", listen_home.MODES)
def test_home(mode):
    if mode == "x3d" and not shutil.which("rtl_433"):
        pytest.skip("requires rtl_433")
    g = next(g for g in GENERATORS if g.type == mode)
    x = g.make(np.random.default_rng(7), 1)
    rate = int(g.rate_hz)

    def run(y):
        return list(listen_home.read(y, rate, mode))

    noise = np.random.default_rng(28).normal(size=len(x)) * 0.001
    rows = run(x + noise)
    assert rows and all(row[2]["parties"] for row in rows)
    assert not run(noise)
    assert not run(x * np.exp(2j * np.pi * 0.45 * np.arange(len(x))) + noise)


def test_zone_records():
    data = {"opcode": "30c9", "body_hex": "01083402ff38037fff"}
    assert [v["value"] for v in listen_home.temperatures(data)] == [21, -2]
    assert not listen_home.temperatures(dict(data, body_hex="0108"))


def _ram_frame(opcode, payload, header=0x34, *, check=0):
    head = bytes([header, 0, 0, 2]) + bytes.fromhex(opcode)
    raw = head + bytes([len(payload)]) + payload
    return raw + bytes([(check - sum(raw)) % 256])


@pytest.mark.parametrize(
    ("opcode", "payload", "facts", "readings"),
    [
        ("0008", "0264", {"domain_index": 2}, {"relay_demand_pct": 50}),
        ("3ef0", "0325ff", {"actuator_flags": 255}, {"modulation_pct": 18.5}),
        ("3ef0", "032500000000", {"actuator_flags": 0}, {"modulation_pct": 37}),
        (
            "3ef1",
            "0200250011c8ff",
            {"cycle_countdown_s": 37, "actuator_countdown_s": 17},
            {"modulation_pct": 100},
        ),
        (
            "1100",
            "fc1806080000c800",
            {
                "cycle_rate_per_hour": 6,
                "minimum_on_min": 1.5,
                "minimum_off_min": 2,
                "proportional_band_C": 2,
            },
            {},
        ),
        ("1260", "0014b4", {"dhw_index": 0}, {"dhw_temperature_C": 53}),
        (
            "12a0",
            "002d085204b0",
            {"sensor_index": 0},
            {"humidity_pct": 45, "indoor_temperature_C": 21.3, "dew_point_C": 12},
        ),
        ("3150", "0120", {"zone_indices": [1]}, {"heat_demand_pct": 16}),
        (
            "3150",
            "012002ca",
            {"zone_indices": [1, 2]},
            {"heat_demand_pct_1_0": 16, "heat_demand_pct_2_1": 100},
        ),
        ("1060", "03a001", {"battery_low": False}, {"battery_pct": 80}),
        (
            "313f",
            "00f08e1d571d0207e8",
            {"device_time": "2024-02-29T23:29:14", "daylight_saving": True},
            {},
        ),
        (
            "10e0",
            "0000002a1900000300001d0207e81c0207e8" + "582d4d4f44" + "00" * 5,
            {"device_model": "X-MOD", "product_id": 25, "device_date_1": "2024-02-29"},
            {},
        ),
        (
            "3220",
            "0040192a80",
            {"opentherm": {"index": 0, "message_type": 4, "data_id": 25}},
            {"boiler_temperature_C": 42.5},
        ),
    ],
)
def test_clear_ramses_telemetry(opcode, payload, facts, readings):
    raw = _ram_frame(opcode, bytes.fromhex(payload))
    decoded = listen_home.parse_frame(raw)
    assert decoded and decoded == listen_home.parse_frame(raw)
    assert {key: decoded["telemetry"][key] for key in facts} == facts
    assert {r["name"]: r["value"] for r in decoded["measurements"]} == readings


def test_ramses_iq_and_wire_replay_agree():
    class Relay(np.random.Generator):
        def bytes(self, length):
            return {5: bytes.fromhex("000002 0008"), 2: bytes.fromhex("0264")}[length]

    wave = ramses(Relay(np.random.PCG64(5)), header=0x14, payload=2)
    [(_, check, live)] = listen_home.read(np.pad(wave, 8000), 460800, "ramses2")
    replay = listen_home.parse_frame(bytes.fromhex(live["frame_hex"]))
    assert check == "sum8 sum-zero" and replay
    assert live["telemetry"] == replay["telemetry"] == {"domain_index": 2}
    assert (
        live["measurements"]
        == replay["measurements"]
        == [{"name": "relay_demand_pct", "unit": "%", "value": 50}]
    )


def test_ramses_rejects_invalid_and_non_reading_payloads():
    raw = _ram_frame("0008", b"\x02\x64")
    assert listen_home.parse_frame(raw[:-1]) is None
    assert listen_home.parse_frame(raw[:-1] + bytes([raw[-1] ^ 1])) is None
    malformed = raw[:6] + b"\x01" + raw[7:-1] + bytes([(raw[-1] + 1) % 256])
    assert listen_home.parse_frame(malformed) is None  # correct sum, bad length
    assert listen_home.parse_frame(_ram_frame("0008", b"\x02\x64", 0xB4, check=1)) is None
    for opcode, payload in (
        ("0008", "02"),
        ("0008", "02ff"),
        ("1260", "007fff"),
        ("12a0", "00ff"),
        ("3150", "023102"),
        ("1060", "000000"),
        ("1060", "006402"),
        ("313f", "00f00100001e0207e8"),
        ("3220", "00c0192a80"),
        ("2435", "0102"),
    ):
        decoded = listen_home.parse_frame(_ram_frame(opcode, bytes.fromhex(payload)))
        assert decoded and not decoded["measurements"], opcode
        assert "device_time" not in decoded.get("telemetry", {})
    request = listen_home.parse_frame(_ram_frame("0008", b"\x02\x64", 0x04))
    assert request and "measurements" not in request and "telemetry" not in request


def test_weak_r2():
    from scipy import signal

    from airsweeper.synth.srd import zwave_burst

    rate = 250000
    rng = np.random.default_rng(10)
    wave = signal.resample_poly(np.pad(zwave_burst(rng, "R2"), (4000, 4000)), 5, 8)
    noise = rng.normal(size=wave.size) + 1j * rng.normal(size=wave.size)
    iq = wave * np.exp(2j * np.pi * 8100 * np.arange(wave.size) / rate) + 0.45 * noise
    # The generator sends an S2 command and a clear acknowledgement.
    assert len(list(listen_home.frames(iq, rate, "zwave"))) == 2
    rows = list(listen_home.read(iq, rate, "zwave"))
    assert len(rows) == 2
    assert all(check == "XOR-8" and data["variant"] == "R2" for _, check, data in rows)
    s2 = next(data for _, _, data in rows if data["frame_type"] == 1)
    assert s2["command_class"] == 0x9F and s2["encrypted"] is True
    assert s2["header_only"] is True
    assert not {"frame_hex", "body_hex", "parameters_hex", "payload_hex"} & s2.keys()
    ack = next(data for _, _, data in rows if data["frame_type"] == 3)
    assert ack.get("encrypted") is None and "frame_hex" in ack
