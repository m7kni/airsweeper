import shutil

import numpy as np
import pytest

from airsweeper import listen_sensors
from airsweeper.synth import sensors, srd


def test_sensor_units():
    data = listen_sensors.typed(
        {
            "model": "example",
            "id": "001",
            "pressure_kPa": 225,
            "temperature_C": 14,
            "humidity": 41,
            "flags": 1,
        }
    )
    assert data["parties"][0]["value"] == "001"
    assert [v["unit"] for v in data["measurements"]] == ["kPa", "°C", "%"]


@pytest.mark.parametrize(
    "mode", ["telemetry-crc8", "toyota-tpms", "sensor-weather", "sensor-tyre", "sensor-meter"]
)
def test_read(mode):
    if mode != "telemetry-crc8" and not shutil.which("rtl_433"):
        pytest.skip("external rtl_433 needed")
    g = next(x for x in (*sensors.GENERATORS, *srd.GENERATORS) if x.type == mode)
    rate = int(g.rate_hz)
    rng = np.random.default_rng(7)
    x = g.make(rng, 1)
    noise = 0.001 * (rng.normal(size=x.size) + 1j * rng.normal(size=x.size))

    def run(y):
        return list(
            listen_sensors.read(y, rate, "sensor-rtl433" if mode.startswith("sensor-") else mode)
        )

    rows = run(x + noise)
    assert rows
    if mode == "telemetry-crc8":
        assert len(rows[0][2]["frame_hex"]) == 16
    else:
        assert rows[0][2]["parties"]
    assert not run(noise)
    assert not run(x * np.exp(2j * np.pi * 0.45 * np.arange(len(x))) + noise)


def test_unchecked_pulses(monkeypatch):
    class Result:
        stdout = b'{"model":"Eurochron-TH","temperature_C":22,"id":17}'

    def run(command, **kwargs):
        assert set(kwargs["env"]) == {"PATH"}
        return Result()

    monkeypatch.setattr(listen_sensors.subprocess, "run", run)
    samples = np.ones(10000, complex)
    [(_, check, fields)] = listen_sensors.read(samples, 250000, "eurochron")
    assert check is None and fields["certainty"] == "measured"
    [(_, row)] = listen_sensors.observations(samples, 250000)
    assert not row["passed"] and row["decoded"]["measurements"][0]["unit"] == "°C"


def test_telemetry_with_louder_short_bursts():
    from scipy import signal

    rng = np.random.default_rng(107)
    rate = 150000
    wave = signal.resample_poly(srd.telemetry(rng, sequence=5), rate, 387240)
    noise = 0.035 * (rng.normal(size=rate) + 1j * rng.normal(size=rate))
    for start in (0.251, 0.551):
        i = round(rate * start)
        noise[i : i + 900] += np.exp(2j * np.pi * 10000 * np.arange(900) / rate)

    def read(samples):
        return list(listen_sensors.read(samples, rate, "telemetry-crc8"))

    x = noise.copy()
    i = rate // 4
    x[i : i + len(wave)] += 0.15 * wave
    [row] = read(x)
    assert row[2]["sequence"] == 5
    assert row[0] == pytest.approx(0.278, abs=0.002)
    assert not read(noise)
    assert not read(rng.permutation(x))
    assert not read(x * np.exp(2j * np.pi * 0.41 * np.arange(len(x))))
    assert read(wave)[0][2]["frame_hex"] == row[2]["frame_hex"]
    bad = signal.resample_poly(srd.telemetry(rng, bad=True), rate, 387240)
    assert not read(bad)


def test_tyre_pass_keeps_only_checked_unprotected_tyres(monkeypatch):
    class Result:
        stdout = b"""
{"model":"BMW-GEN5","mic":"CRC"}
{"model":"Toyota","mic":"CRC"}
{"model":"Toyota"}
{"model":"Toyota","mic":"CRC","encrypted":1}
{"model":"BMW-GEN5","mic":"CRC","protected":1}
{"model":"Citroen","mic":"CRC"}
{"model":"Schrader-Motorcycle","mic":"CRC"}
{"model":"Elster-PowerMeter","mic":"CRC"}
"""

    monkeypatch.setattr(listen_sensors.subprocess, "run", lambda *_, **kw: Result())
    samples = np.ones(10000, complex)

    def models(mode):
        return [v["model"] for _, _, v in listen_sensors.read(samples, 250000, mode)]

    assert models("sensor-rtl433") == ["BMW-GEN5", "Toyota", "Citroen"]
    assert models("tyre-rtl433") == ["Toyota", "Citroen"]
    samples[2500:3875] = 10
    rows = list(listen_sensors.read(samples, 250000, "tyre-rtl433"))
    assert [row[2]["model"] for row in rows] == ["Toyota", "Citroen", "BMW-GEN5"]
    assert rows[2][0] == pytest.approx(0.010)


def test_tyre_native_retry(monkeypatch):
    import json
    from types import SimpleNamespace

    from airsweeper.listen_fields import packets
    from airsweeper.synth.scene import resample

    iq = resample(sensors.tyre(np.random.default_rng(9)), 500_000, 250_000)
    iq = np.pad(iq, (5000, 5000))
    # Digital zeros are file padding, not the idle floor between bursts.
    iq += np.random.default_rng(17).normal(0, 0.01, len(iq))
    calls = []
    replies = [
        {"model": "Renault", "mic": "CRC", "time": t, "id": 1, "pressure_kPa": 215}
        for t in (0.020, 0.0794, 0.1388)
    ]
    primary = []

    def run(cmd, **kwargs):
        rate = int(cmd[cmd.index("-s") + 1])
        calls.append(rate)
        rows = primary if rate == 1_000_000 else replies
        return SimpleNamespace(stdout=b"\n".join(json.dumps(row).encode() for row in rows))

    monkeypatch.setattr(listen_sensors, "run_program", run)

    def read(samples):
        calls.clear()
        return [(t, data["model"]) for t, _, data in packets(samples, 250_000, "tyre-rtl433")]

    assert read(iq) == [(0.020, "Renault"), (0.0794, "Renault"), (0.1388, "Renault")]
    assert calls == [1_000_000, 250_000]
    replies.append(dict(replies[0], time=0.0201))
    assert read(iq) == [(0.020, "Renault"), (0.0794, "Renault"), (0.1388, "Renault")]
    replies.pop()
    assert not read(np.ones_like(iq))
    assert calls == [1_000_000]
    replies.pop()
    replies.pop()
    assert not read(iq), "a single native report cannot confirm a tyre"
    primary.append({"model": "Toyota", "mic": "CRC", "time": 0.62})
    assert read(iq) == [(pytest.approx(0.02), "Toyota")]
    assert calls == [1_000_000]


@pytest.mark.skipif(not shutil.which("rtl_433"), reason="external rtl_433 needed")
def test_tyre_channel_widths(tmp_path):
    from airsweeper.harvest.stream import Tuning, windows
    from airsweeper.listen_fields import packets
    from airsweeper.synth import generators
    from airsweeper.synth.scene import Placement
    from tests.helpers import record

    hz = 433_920_000
    for seed in (1, 2, 3):
        placement = Placement(generators()["sensor-tyre"], hz, 15)
        meta, source = record(tmp_path, [placement], 1, seed, hz - 125_000, 1_000_000)
        source.close()
        tunes = {Tuning(hz, width) for width in (95_000, 250_000)}
        found = {}
        readings = {}
        for _, tune, channel, _ in windows(tmp_path / meta.file, meta, tunes):
            reports = list(packets(channel.iq, channel.rate_hz, "tyre-rtl433"))
            assert {data["model"] for _, _, data in reports} == {"Renault"}
            found[tune.width] = [t for t, _, _ in reports]
            readings[tune.width] = [
                (check, data["pressure_kPa"], data["temperature_C"]) for _, check, data in reports
            ]
        # Two trains of three separate bursts, not two views of the same packet.
        assert len(found[95_000]) == 6
        assert min(np.diff(found[95_000])) > 0.05
        # Compare native timestamps with the transmitted chips, not the padded
        # decoder's block boundaries. Each repeat follows 180 chips and 50 ms idle.
        assert found[95_000][:3] == pytest.approx([0.1, 0.15936, 0.21872], abs=0.002)
        assert readings[250_000] == readings[95_000]


def test_scanned_checks_need_independent_evidence(monkeypatch):
    import json

    def read(*events):
        class Result:
            stdout = b"\n".join(json.dumps(event).encode() for event in events)

        monkeypatch.setattr(listen_sensors.subprocess, "run", lambda *_, **kw: Result())
        return [
            v for _, _, v in listen_sensors.read(np.ones(2000, complex), 250000, "sensor-rtl433")
        ]

    one = {
        "model": "Elster-PowerMeter",
        "mic": "CRC",
        "id": "101",
        "flags": 0,
        "dst": "8",
        "time": 0.7,
        "data_raw": "ab" * 18,
    }
    two = {**one, "time": 0.8}
    assert not read(one)
    assert not read(one, one, {**two, "id": "102"}, {**two, "encrypted": 1}, {**two, "mic": None})
    assert len(read(one, two)) == 2
    beacon = {**one, "flags": 8, "dst": "0", "data_raw": "00" * 30}
    assert len(read(beacon)) == 1
    for change in ({"flags": 0}, {"dst": "2"}, {"data_raw": "00" * 29}):
        assert not read({**beacon, **change})
    other = {"model": "Elster-PowerMeter2", "mic": "CRC", "id": "303", "time": 0.9}
    assert not read(other)
    assert len(read(other, {**other, "time": 1.1})) == 2
    tag = {"model": "CTT-Tag", "mic": "CRC", "id": 12, "time": 0.75}
    assert not read(tag, {**tag, "time": 0.91, "id": 13})
    assert len(read(tag, {**tag, "time": 0.91})) == 2
    truck = {"model": "Truck", "mic": "CHECKSUM", "pressure_kPa": 1200, "wheel": 6}
    assert len(read(truck)) == 1
    assert not read({**truck, "pressure_kPa": 1201})
    assert not read({**truck, "wheel": 7})
    assert len(read({**truck, "wheel": 0, "pressure_kPa": 0})) == 1


def test_short_clip_native_retry_keeps_each_checked_packet_once(monkeypatch):
    from types import SimpleNamespace

    def run(command, **kwargs):
        if command[command.index("-s") + 1] == "1000000":
            # The first transmission survives resampling and padding.
            return SimpleNamespace(stdout=b'{"time":0.61,"model":"Toyota","mic":"CRC"}')
        assert len(kwargs["input"]) == 4 * 25000
        return SimpleNamespace(
            stdout=b"""
{"time":0.002,"model":"Toyota","mic":"CRC"}
{"time":0.021,"model":"Toyota","mic":"CRC"}
{"time":0.025,"model":"Toyota","mic":"CRC","protected":true}
{"time":0.027,"model":"Elster-PowerMeter","mic":"CRC","id":10}
{"time":0.028,"model":"Citroen","mic":"CRC"}
{"time":0.029,"model":"Abarth-124Spider","mic":"CRC"}
{"time":0.031,"model":"Toyota","mic":"CRC","freq1":100.08,"freq2":100.18}
"""
        )

    monkeypatch.setattr(listen_sensors, "run_program", run)
    samples = np.ones(25000, np.complex64)
    rows = list(listen_sensors.read(samples, 500000, "sensor-rtl433"))
    assert [data["model"] for _, _, data in rows] == [
        "Toyota",
        "Toyota",
        "Citroen",
        "Abarth-124Spider",
    ]
    assert [t for t, _, _ in rows] == pytest.approx([0.01, 0.021, 0.028, 0.029])
    assert len(list(listen_sensors.read(np.tile(samples, 4), 500000, "sensor-rtl433"))) == 1


def test_long_clip_checks_tone_pair_centre(monkeypatch):
    from types import SimpleNamespace

    # The neighbour has one tone near the channel, but its midpoint is 150 kHz away.
    reports = b"""
{"time":0.65,"model":"Toyota","mic":"CRC","id":1,"freq1":100.09,"freq2":100.21}
{"time":0.75,"model":"Toyota","mic":"CRC","id":2,"freq1":99.94,"freq2":100.06}
"""
    monkeypatch.setattr(
        listen_sensors, "run_program", lambda *a, **kw: SimpleNamespace(stdout=reports)
    )
    rows = listen_sensors.read(np.ones(100000, np.complex64), 500000, "sensor-rtl433")
    assert [data["id"] for _, _, data in rows] == [2]


@pytest.mark.parametrize("model", ["Renault-0435R", "TFA-Marbella", "Schrader-Motorcycle"])
def test_weak_sensor_needs_two_bursts_in_the_same_pass(monkeypatch, model):
    import json
    from types import SimpleNamespace

    rate = sensors.RATE
    rng = np.random.default_rng(23)
    iq = (rng.normal(size=rate) + 1j * rng.normal(size=rate)) * 0.003
    wave = sensors.tyre(rng)
    for start in (rate // 5, rate * 3 // 5):
        iq[start : start + len(wave)] += wave

    def read(*reports):
        lines = b"\n".join(json.dumps(report).encode() for report in reports)
        monkeypatch.setattr(
            listen_sensors, "run_program", lambda *a, **kw: SimpleNamespace(stdout=lines)
        )
        return list(listen_sensors.read(iq, rate, "sensor-rtl433"))

    first = {"model": model, "id": 7, "temperature_C": 25, "mic": "CRC", "time": 0.8}
    second = {**first, "time": 1.2}
    for other in (
        {**first, "time": 0.804},  # another clock on the same burst
        {**first, "time": 0.4},  # leading padding
        {**second, "time": 1.05},  # no burst there
        {**second, "id": 8},
        {**second, "temperature_C": 26},
    ):
        reports = read(first, other)
        if other["id"] == first["id"]:
            assert reports
        for _, check, fields in reports:
            assert check == "rtl_433 CRC (8 bits)"
            assert fields["certainty"] == "unconfirmed"
            assert "parties" not in fields and not fields.get("measurements")
            assert "temperature_C" in fields
    copies = read(first, second)
    assert len(copies) == 2
    assert all(f["parties"] and f["measurements"] for _, _, f in copies)


@pytest.mark.skipif(not shutil.which("rtl_433"), reason="external rtl_433 needed")
@pytest.mark.parametrize("direction", [-1, 1])
def test_tyre_with_strong_neighbour(direction):
    """One of the neighbour's FSK tones falls within the centre tolerance."""
    rng = np.random.default_rng(81)
    rate = sensors.RATE
    target = sensors.tyre(rng)
    loud = sensors.tyre(rng)
    offset = direction * 160000
    loud *= np.exp(2j * np.pi * offset * np.arange(len(loud)) / rate)
    noise = 0.003 * (rng.normal(size=rate) + 1j * rng.normal(size=rate))
    noise[rate // 2 : rate // 2 + len(loud)] += 4 * loud

    def read(iq):
        return [
            data
            for _, check, data in listen_sensors.read(iq, rate, "sensor-rtl433")
            if check and data.get("parties")
        ]

    assert not read(noise)
    # The generator sends the same frame three times. A solitary
    # CRC match beside the louder neighbour is still reviewable.
    one = target[: len(target) // 3]
    single = noise.copy()
    single[rate // 10 : rate // 10 + len(one)] += one
    assert not read(single)
    frames = list(listen_sensors.read(single, rate, "sensor-rtl433"))
    assert any(f["model"] == "Renault" and f["certainty"] == "unconfirmed" for _, _, f in frames)
    noise[rate // 10 : rate // 10 + len(target)] += target
    seen = read(noise)
    assert seen and all(data["model"] == "Renault" for data in seen)


def test_conflicting_tyre_models_do_not_confirm_each_other(monkeypatch):
    """The same pulse train can satisfy even the longer of two different checks."""
    import json
    from types import SimpleNamespace

    rng = np.random.default_rng(3)
    iq = np.zeros(sensors.RATE, np.complex64)
    wave = sensors.tyre(rng)
    start = sensors.RATE // 10
    iq[start : start + len(wave)] = wave
    rows = [
        {"model": model, "mic": "CRC", "id": 8, "temperature_C": value, "time": t}
        for t in (0.700, 0.75936, 0.81872)
        for model, value in (("Renault", 24), ("Abarth-124Spider", 125))
    ]
    output = b"\n".join(json.dumps(r).encode() for r in rows)
    monkeypatch.setattr(
        listen_sensors, "run_program", lambda *a, **kw: SimpleNamespace(stdout=output)
    )
    seen = list(listen_sensors.read(iq, sensors.RATE, "sensor-rtl433"))
    assert len(seen) == 6
    for _, check, fields in seen:
        assert check and fields["certainty"] == "disputed"
        assert not fields.get("parties") and not fields.get("measurements")


@pytest.mark.parametrize(
    ("rate", "offset", "expected"),
    [(150000, 30000, 1), (150000, -30000, 1), (150000, 49000, 0), (120000, 60000, 0)],
)
def test_telemetry_checks_both_tones_and_leading_carrier(rate, offset, expected):
    from scipy.signal import resample_poly

    wave = resample_poly(srd.telemetry(np.random.default_rng(9)), rate, 387240)
    shifted = wave * np.exp(2j * np.pi * offset * np.arange(wave.size) / rate)
    rows = list(listen_sensors.read(np.pad(shifted, rate // 5), rate, "telemetry-crc8"))
    assert len(rows) == expected
    if expected:
        assert rows[0][1] == "CRC-8/MAXIM-DOW"


def test_typed_party_keys_and_units():
    data = listen_sensors.typed(
        {
            "model": "Invented-Meter",
            "device": "D1",
            "sensor_id": 7,
            "unit": "U2",
            "address": "A3",
            "serial": 9,
            "uv_sensor_id": 4,
            "power_kW": 1.5,
            "volume_m3": 2,
            "rain_mm_h": 3,
            "co2_ppm": 420,
            "hcho_ppb": 12,
            "depth_cm": 8,
            "distance_km": 4,
        }
    )
    assert [p["value"] for p in data["parties"]] == ["D1", "7", "U2", "A3", "9", "4"]
    units = {v["name"]: v["unit"] for v in data["measurements"]}
    assert units == {
        "power_kW": "kW",
        "volume_m3": "m³",
        "rain_mm_h": "mm/h",
        "co2_ppm": "ppm",
        "hcho_ppb": "ppb",
        "depth_cm": "cm",
        "distance_km": "km",
    }


def test_unlisted_crc_and_four_bit_models(monkeypatch):
    class Result:
        stdout = b"""
{"model":"Citroen","mic":"CHECKSUM","id":1,"pressure_kPa":215,"frame_hex":"00ff"}
{"model":"LaCrosse-WS700027","mic":"CHECKSUM","id":2,"temperature_C":21}
{"model":"Invented-Model","mic":"CRC","id":3,"temperature_C":22}
{"model":"Invented-Other","mic":"CHECKSUM","id":4,"temperature_C":23}
"""

    monkeypatch.setattr(listen_sensors, "run_program", lambda *_, **kw: Result())
    rows = [
        row for _, _, row in listen_sensors.read(np.ones(2000, complex), 250_000, "sensor-rtl433")
    ]
    by_model = {row["model"]: row for row in rows}
    assert set(by_model) == {"Citroen", "LaCrosse-WS700027", "Invented-Model"}
    assert by_model["Citroen"]["frame_hex"] == "00ff"
    assert by_model["Invented-Model"]["parties"][0]["value"] == "3"


def test_zero_bit_sensor_corroborates_and_keeps_partial(monkeypatch):
    import json
    from types import SimpleNamespace

    rate = 1_000_000
    rng = np.random.default_rng(43)
    iq = (rng.normal(size=300_000) + 1j * rng.normal(size=300_000)) * 0.003
    for start in (50_000, 200_000):
        iq[start : start + 10_000] += 1.0
    iq = iq.astype(np.complex64)

    def read(*reports):
        lines = b"\n".join(json.dumps(report).encode() for report in reports)
        monkeypatch.setattr(
            listen_sensors, "run_program", lambda *a, **kw: SimpleNamespace(stdout=lines)
        )
        return list(listen_sensors.read(iq, rate, "sensor-rtl433", partials=True))

    one = {
        "model": "Nexus-TH",
        "mic": "CHECKSUM",
        "id": 42,
        "temperature_C": 19,
        "humidity": 51,
        "time": 0.650,
    }
    two = {**one, "time": 0.800}
    [(_, check, partial)] = read(one)
    assert check is None and partial["partial_decode"]["reason"] == "no_check"
    assert partial["decoded"]["temperature_C"] == 19
    assert partial["decoded"]["humidity"] == 51
    assert "parties" not in partial["decoded"]
    rows = read(one, two)
    assert len(rows) == 2 and all(row[1] == "rtl_433 CHECKSUM (0 bits)" for row in rows)
    assert all(row[2]["parties"][0]["value"] == "42" for row in rows)
    mismatched = read(one, {**two, "temperature_C": 20})
    assert len(mismatched) == 2
    assert all(
        check is None and row["partial_decode"]["reason"] == "no_check"
        for _, check, row in mismatched
    )


def test_weak_sensor_needs_separate_bursts_not_report_times(monkeypatch):
    import json
    from types import SimpleNamespace

    rate = 1_000_000
    rng = np.random.default_rng(41)
    iq = (rng.normal(size=300_000) + 1j * rng.normal(size=300_000)) * 0.003
    iq[150_000:160_000] += 1.0
    first = {
        "model": "Renault-0435R",
        "id": 7,
        "temperature_C": 25,
        "mic": "CRC",
        "time": 0.750,
    }
    reports = (first, {**first, "time": 0.754})
    lines = b"\n".join(json.dumps(report).encode() for report in reports)
    monkeypatch.setattr(
        listen_sensors, "run_program", lambda *a, **kw: SimpleNamespace(stdout=lines)
    )
    rows = list(listen_sensors.read(iq.astype(np.complex64), rate, "sensor-rtl433"))
    assert len(rows) == 2
    for _, check, fields in rows:
        assert check == "rtl_433 CRC (8 bits)"
        assert fields["certainty"] == "unconfirmed"
        assert "parties" not in fields and not fields.get("measurements")
        assert fields["temperature_C"] == 25
