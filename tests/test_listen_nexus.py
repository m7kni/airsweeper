"""Invented overlapping thermometer layouts through the private observation path."""

import json
from types import SimpleNamespace

import numpy as np
import pytest

from airsweeper import listen_fields, listen_sensors, listen_store
from airsweeper.harvest.events import packet_events
from airsweeper.sigmf import Meta
from airsweeper.synth import pulses

RATE = 250000
NEXUS = 0x5E_9_03A_F_2D  # also reads as a plausible Eurochron, with the battery reversed
EURO = 0x5E_10_3E_0D7


def train(word, copies=3, bits=36):
    return pulses.ppm(None, bits, copies, word=word)[0]


def reports(monkeypatch, *rows):
    """The outside program asked for Eurochron only can report both trains as such."""
    lines = []
    for delay, word in rows:
        event = {
            "time": delay + 0.6,
            "model": "Eurochron-TH",
            "id": 94,
            "battery_ok": 1 - (word >> 27 & 1),
            "button": word >> 24 & 1,
            "humidity": word >> 12 & 255,
            "temperature_C": ((word & 4095) - (4096 if word & 2048 else 0)) / 10,
        }
        lines.append(json.dumps(event).encode())
    result = SimpleNamespace(stdout=b"\n".join(lines))
    monkeypatch.setattr(listen_sensors, "run_program", lambda *a, **kw: result)


def stored(tmp_path, iq):
    raw = list(listen_fields.packets(iq, RATE, "eurochron"))
    meta = Meta("generated", "cf32_le", RATE, 0, 0, "2026-01-01T00:00:00Z", "gen")
    channel = SimpleNamespace(
        times=[SimpleNamespace(start=0)],
        seconds=len(iq) / RATE,
        candidate=SimpleNamespace(centre_hz=433920000, width_hz=48000),
    )
    rows = packet_events(meta, channel, "packet-eurochron", True, raw)
    with listen_store.run(tmp_path / "test.db", {}) as (db, run):
        listen_store.write(db, run, tmp_path, rows, {"path": "generated", "start": meta.start})
        # Issue 847 puts repeated unchecked fields in the partial envelope.
        # Storage support lands independently. Never project these as facts.
        assert not db.execute("SELECT 1 FROM messages WHERE passed=1").fetchall()
        observed = [
            json.loads(data)["facts"]
            for (data,) in db.execute("SELECT fields FROM observations ORDER BY sample_offset")
        ]
        assert observed == [data for _, _, data in raw if "partial_decode" not in data]
        return [data for _, _, data in raw]


@pytest.mark.parametrize("reverse", [False, True])
def test_nexus_overlap(tmp_path, monkeypatch, reverse):
    words = [NEXUS, EURO][:: -1 if reverse else 1]
    first, second = map(train, words)
    reports(monkeypatch, (0.02, words[0]), (0.02 + len(first) / RATE, words[1]))
    rows = stored(tmp_path, np.concatenate([first, second]))
    if reverse:
        rows.reverse()
    partial, euro = rows
    assert partial["passed"] is None
    assert partial["partial_decode"]["reason"] == "repeat_only"
    nexus = partial["decoded"]
    assert nexus["alternatives"] == ["Eurochron-TH"]
    assert nexus["frame_hex"] == f"{NEXUS << 4:010x}"
    assert nexus["model"] == "Nexus-TH"
    assert nexus["temperature_C"] == 5.8 and nexus["humidity"] == 45
    assert nexus["battery_ok"] == 1 and nexus["channel"] == 2 and "button" not in nexus
    assert not {"parties", "measurements", "id"} & nexus.keys()
    assert euro["model"] == "Eurochron-TH" and euro["button"] == 1
    assert euro["temperature_C"] == 21.5 and euro["humidity"] == 62
    assert euro["certainty"] == "measured"


@pytest.mark.parametrize("humidity", [0, 100])
def test_nexus_beside_carrier(monkeypatch, humidity):
    reports(monkeypatch)
    iq = train(0x5E_2_FC9_F_00 | humidity, copies=6)
    neighbour = 3 * np.exp(2j * np.pi * 18000 * np.arange(len(iq)) / RATE)
    [(delay, check, fields)] = listen_sensors.read(iq + neighbour, RATE, "eurochron")
    assert check is None and delay == pytest.approx(0.02, abs=0.001)
    fields = fields["decoded"]
    assert fields["model"] == "Nexus-TH" and fields["temperature_C"] == -5.5
    assert fields["humidity"] == humidity and fields["battery_ok"] == 0 and fields["channel"] == 3


def test_disagreement_in_first_row(monkeypatch):
    damaged = train(NEXUS ^ 1, 1)[:-5000]
    reports(monkeypatch, (0.02, NEXUS))
    iq = np.concatenate([damaged, train(NEXUS)[5000:]])
    [(_, check, fields)] = listen_sensors.read(iq, RATE, "eurochron")
    assert check is None and fields["decoded"]["model"] == "Nexus-TH"


@pytest.mark.parametrize("missing", [1, 2])
def test_damaged_middle_rows_do_not_split_a_train(monkeypatch, missing):
    reports(monkeypatch)
    iq = train(NEXUS, 7 + missing)
    period = (len(iq) - 10000) // (7 + missing)
    # Erase part of each middle row, leaving the later copies on their clock.
    for i in range(3, 3 + missing):
        start = 5000 + i * period
        iq[start + period // 3 : start + period // 2] = 0
    [(delay, check, item)] = listen_fields.packets(iq, RATE, "eurochron")
    assert delay == pytest.approx(0.02, abs=0.001)
    assert check is None and item["partial_decode"]["reason"] == "repeat_only"
    assert item["decoded"]["frame_hex"] == f"{NEXUS << 4:010x}"


def test_external_times_from_two_damaged_leading_rows(monkeypatch):
    prefix = train(NEXUS ^ 1, 2)[:-5000]
    iq = np.concatenate([prefix, train(NEXUS, 5)[5000:]])
    reports(monkeypatch, (0.02, NEXUS))
    [(_, check, item)] = listen_fields.packets(iq, RATE, "eurochron")
    assert check is None and item["passed"] is None
    assert item["decoded"]["model"] == "Nexus-TH"
    assert item["decoded"]["temperature_C"] == 5.8 and item["decoded"]["humidity"] == 45
    assert "measurements" not in item["decoded"]

    # Even a single different button flag makes this a separate reading.
    reports(monkeypatch, (0.02, NEXUS ^ (1 << 24)))
    other, nexus = listen_fields.packets(iq, RATE, "eurochron")
    assert other[2]["model"] == "Eurochron-TH" and other[2]["button"] == 0
    assert nexus[2]["decoded"]["model"] == "Nexus-TH"


def test_independent_trains_and_filters(tmp_path, monkeypatch):
    # No outside reports. Keep two separate transmissions of the same
    # reading, including a detuned one outside the narrow passband.
    first = train(NEXUS, 7)
    second = first * np.exp(2j * np.pi * 15000 * np.arange(len(first)) / RATE)
    iq = np.concatenate([first, second])
    iq += 0.03 * np.random.default_rng(14).standard_normal(2 * len(iq)).view(complex)
    reports(monkeypatch)
    assert [r["decoded"]["model"] for r in stored(tmp_path, iq)] == ["Nexus-TH", "Nexus-TH"]
    assert not list(
        listen_sensors.read(
            first * np.exp(2j * np.pi * 0.4 * np.arange(len(first))), RATE, "eurochron"
        )
    )


def test_nexus_rejects(tmp_path, monkeypatch):
    reports(monkeypatch)
    noise = np.random.default_rng(9).standard_normal(RATE).view(complex)
    assert not stored(tmp_path, noise)
    for iq in (
        train(NEXUS, 2),
        train(0),
        train(NEXUS, bits=37),
        train(0x5E_2_FC9_E_12),
        train(0x5E_2_7FF_F_12),
        train(0x5E_3_0CC_F_12),
        np.concatenate([train(NEXUS, 2), train(NEXUS, 1)]),
    ):
        assert not list(listen_sensors.read(iq, RATE, "eurochron"))
    # Channel 3 sets a reserved Eurochron bit, so neither layout is valid.
    invalid = 0x5E_A_03A_F_65
    reports(monkeypatch, (0.02, invalid))
    assert not stored(tmp_path, train(invalid))
    result = SimpleNamespace(stdout=b'{"model":"Nexus-TH","humidity":45,"mic":"CRC"}')
    monkeypatch.setattr(listen_sensors, "run_program", lambda *a, **kw: result)
    assert not list(listen_sensors.read(train(NEXUS), RATE, "sensor-rtl433"))


def test_cold_eurochron(monkeypatch):
    # Negative temperatures can start with F but need not be a plausible Nexus humidity.
    cold = 0x5E_10_3E_FC9
    reports(monkeypatch, (0.02, cold))
    [(_, check, fields)] = listen_sensors.read(train(cold), RATE, "eurochron")
    assert check is None and fields["model"] == "Eurochron-TH"
    assert fields["temperature_C"] == -5.5 and fields["humidity"] == 62
