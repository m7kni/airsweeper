"""Synthetic regressions at the rtl_433 process boundary."""

import json
from types import SimpleNamespace

import numpy as np
import pytest

from airsweeper import listen_devices, listen_sensors
from airsweeper.detectors.base import Context, SliceSubject
from airsweeper.detectors.sensors import Sensors
from airsweeper.model import Candidate, Certainty, Span
from airsweeper.survey import make_survey
from airsweeper.synth import generators
from airsweeper.synth.scene import Placement, mix
from tests.helpers import record


def test_checked_tyre_models(monkeypatch):
    rate = 1_000_000
    placement = Placement(generators()["sensor-tyre"], 433_920_000, 30)
    iq = mix([placement], placement.centre_hz, rate, 1, np.random.default_rng(17))

    first = {"model": "Renault", "mic": "CRC", "time": 0.700, "id": 1, "pressure_kPa": 215}
    other = {"model": "Abarth-124Spider", "mic": "CHECKSUM", "time": 0.890, "id": 2}
    reports = [
        first,
        {**first, "time": 0.759},  # a separate transmission with the same reading
        {**first, "time": 0.819, "id": 3},  # no separate report for this sender
        other,
        {**other, "time": 0.900, "mic": "PARITY"},
        {**other, "time": 0.910, "protected": True},
        {**other, "time": 0.920, "encrypted": True},
        {**other, "time": 0.930, "model": "Citroen"},  # 4-bit checksum protocol
        {**other, "time": 0.940, "model": "ERT-SCM"},
        {**other, "time": 0.950, "model": "Invented-TPMS"},
    ]
    output = b"\n".join(json.dumps(report).encode() for report in reports)
    monkeypatch.setattr(
        listen_sensors, "run_program", lambda *a, **kw: SimpleNamespace(stdout=output)
    )

    rows = list(listen_devices.packets(iq, rate, "tyre-rtl433"))
    assert [(row[2]["model"], row[1]) for row in rows] == [
        ("Renault", "rtl_433 CRC (8 bits)"),
        ("Renault", "rtl_433 CRC (8 bits)"),
        ("Renault", "rtl_433 CRC (8 bits)"),
        ("Abarth-124Spider", "rtl_433 CHECKSUM (16 bits)"),
        ("Citroen", "rtl_433 CHECKSUM (4 bits)"),
    ], "tyre mode must retain checked models beyond Toyota and BMW-GEN5, including 4-bit checks"
    assert [row[0] for row in rows] == pytest.approx([0.100, 0.159, 0.219, 0.290, 0.330])
    assert rows[0][2]["measurements"] == [{"name": "pressure_kPa", "value": 215, "unit": "kPa"}]
    assert rows[1][2]["parties"] == rows[0][2]["parties"]
    assert rows[2][2]["certainty"] == "unconfirmed"
    assert "parties" not in rows[2][2] and "measurements" not in rows[2][2]


def test_ert_sweep_clock(monkeypatch, tmp_path):
    centre = 915_000_000
    placement = Placement(generators()["sensor-meter"], centre, 28)
    candidate = Candidate(
        0, centre - 50_000, centre + 50_000, centre, 28, -15, 0.01, (Span(0.10, 0.11),)
    )
    calls = []

    def rtl433(_, argv, data, suffix, timeout):
        rate = int(argv[argv.index("-s") + 1])
        calls.append((rate, len(data), suffix))
        if len(calls) % 2:
            return b""  # force the louder retry without assuming a signal level
        return b'{"model":"ERT-SCM","mic":"CRC","time":"@0.650000s"}'

    monkeypatch.setattr(Context, "run_tool", rtl433)
    for rate in (1_000_000, 500_000):
        _, reader = record(
            tmp_path, [placement], 1.0, centre_hz=centre, rate_hz=rate, name=f"scene-{rate}"
        )
        with reader:
            subject = SliceSubject(make_survey(reader, burst_map=False), (candidate,), reader)
            [event] = Sensors().examine(subject, Context(centre, rate, 1.0))
        assert (event.type, event.certainty, event.facts["protocol"]) == (
            "sensor-meter",
            Certainty.MEASURED,
            "ERT-SCM",
        )
        assert event.candidate == candidate

    assert [rate for rate, _, _ in calls] == [1_000_000] * 4, (
        "ERT-SCM must reach rtl_433 at 1 MS/s on both passes"
    )
    assert all(suffix.endswith("_1000k.cs16") for _, _, suffix in calls)
    # A changed header alone would halve the byte count for the 500 kS/s input.
    assert [count for _, count, _ in calls] == [calls[0][1]] * 4
