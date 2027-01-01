"""Public beacon reports through the installed command paths, with invented samples only."""

import json
import sqlite3
from contextlib import closing
from dataclasses import replace
from datetime import datetime

import numpy as np
import pytest

from airsweeper import cli, listen_dgps, listen_timebeacons
from airsweeper.sigmf import write_meta
from airsweeper.synth.scene import write_scene
from airsweeper.synth.timebeacons import clock_iq, dgps_bits, msk_iq

_MODES = ("msf60", "dcf77", "tdf162", "dgps")
_RATE = 16000
_TUNE = 1_001_000  # Invented tune, not a beacon frequency or transmitter identifier.


def _listed(capsys):
    assert cli.main(["listen", "modes"]) == 0
    return set(capsys.readouterr().out.split())


def test_timebeacon_registration(capsys):
    assert set(_MODES) <= _listed(capsys), "public beacon modes missing from listen modes"


def _fixture(folder, mode, gap):
    if mode == "dgps":
        values = tuple((n + 7) % 8 for n in range(3 if gap else 70))
        base = msk_iq(dgps_bits(sequences=values), _RATE, 100)
        starts = 17 / _RATE + (2 + 90 * np.arange(len(values))) / 100
        split = 1.1
    else:
        minutes = ((73, 11, 30, 4, 23, 59), (73, 12, 1, 5, 0, 0))
        start = 0.437 if gap else 59.997
        base = clock_iq(mode, _RATE, minutes, lead=start)
        starts = np.array([start, start + 60])
        values = (59, 0)
        split = 61
    # A positive clock fixture starts well after this gap. The negative has the
    # same adjacent stored samples, but declaring an intervening gap must break the check.
    breaks = ((round(split * _RATE), 3 * _RATE),) if gap else ()
    if not gap and mode != "dgps":
        breaks = ((_RATE, 3 * _RATE),)
    # Small invented receiver noise, independent of the wire data.
    noise = np.random.default_rng(32).normal(0, 0.01, (len(base), 2)).astype("f4")
    base = 0.6 * base + noise.view(np.complex64)[:, 0]
    meta = write_scene(folder, "invented", base, _TUNE, _RATE)
    if breaks:
        meta = replace(meta, gaps=breaks, dropped=3 * _RATE)
        write_meta(folder, meta)
    expected = () if gap and mode == "dgps" else (values[0],) if gap else values
    return (folder / "invented.sigmf-meta", meta, expected, starts)


def _readback(filename, meta, mode, values, starts):
    with closing(sqlite3.connect(filename)) as db:
        rows = db.execute(
            "SELECT protocol, check_kind, passed, utc, fields, raw "
            "FROM messages ORDER BY utc, event_key"
        ).fetchall()
        assert not db.execute("SELECT 1 FROM positions LIMIT 1").fetchall()
    expected_check = {
        "msf60": "odd parity",
        "dcf77": "even parity",
        "tdf162": "even parity and Hamming weight",
        "dgps": "RTCM word parity",
    }
    assert [(p, c, ok) for p, c, ok, _, _, _ in rows] == [
        (mode, expected_check[mode], 1) for _ in values
    ]
    times = []
    output = []
    for _, _, _, utc, fields, raw in rows:
        item = json.loads(fields)
        data = item["decoded"]
        assert data["certainty"] == "measured"
        if mode == "dgps":
            assert raw is not None and bytes.fromhex(data["frame_hex"]) == raw
            expected_fields = {
                "certainty",
                "type",
                "message_type",
                "data_words",
                "z_count",
                "sequence",
                "station_health",
                "station_id",
                "parties",
                "frame_hex",
                "symbol_rate",
            }
        else:
            assert raw is None
            expected_fields = {
                "certainty",
                "type",
                "year_of_century",
                "month",
                "day",
                "weekday",
                "hour",
                "minute",
                "utc_offset_minutes",
            }
            if mode == "msf60":
                expected_fields |= {
                    "dut1",
                    "dut1_bits",
                    "summer_time_warning",
                    "summer_time",
                }
            elif mode == "dcf77":
                expected_fields |= {"weather_bits", "r", "a1", "z1", "z2", "a2"}
            else:
                expected_fields |= {
                    "a1",
                    "z1",
                    "z2",
                    "positive_leap_warning",
                    "negative_leap_warning",
                    "holiday_tomorrow",
                    "holiday_today",
                    "hamming_weight",
                }
        assert set(data) == expected_fields
        times.append(
            (datetime.fromisoformat(utc) - datetime.fromisoformat(meta.start)).total_seconds()
        )
        output.append(data["sequence" if mode == "dgps" else "minute"])
    assert tuple(output) == values
    if values:
        elapsed_gap = sum(length for _, length in meta.gaps) / meta.rate_hz
        if meta.gaps and starts[0] < meta.gaps[0][0] / meta.rate_hz:
            elapsed_gap = 0
        assert times == pytest.approx(starts[: len(values)] + elapsed_gap, abs=0.035)


@pytest.mark.parametrize("mode", _MODES)
@pytest.mark.parametrize("gap", [False, True], ids=["seam", "gap"])
def test_timebeacon_commands(tmp_path, capsys, mode, gap):
    assert mode in _listed(capsys), "public beacon modes missing from listen modes"
    fixture, meta, values, starts = _fixture(tmp_path, mode, gap)
    listen_db, harvest = tmp_path / "listen.db", tmp_path / "harvest"
    assert (
        cli.main(
            [
                "listen",
                "1.001",
                "--mode",
                mode,
                "--in",
                str(fixture),
                "--out",
                str(tmp_path / "out"),
                "--data",
                str(tmp_path / "input"),
                "--database",
                str(listen_db),
                "--save-data",
            ]
        )
        == 0
    )
    _readback(listen_db, meta, mode, values, starts)
    assert (
        cli.main(
            [
                "harvest",
                str(fixture),
                "--data",
                str(harvest),
                "--retain",
                "--channel",
                f"{_TUNE}:400:packet-{mode}",
            ]
        )
        == 0
    )
    harvest_db = harvest / "harvest.db"
    _readback(harvest_db, meta, mode, values, starts)
    expected_version = listen_dgps.VERSION if mode == "dgps" else listen_timebeacons.VERSION
    with closing(sqlite3.connect(harvest_db)) as db:
        assert db.execute("SELECT DISTINCT version FROM work").fetchall() == [(expected_version,)]
        assert db.execute("SELECT DISTINCT certainty FROM harvest WHERE frames > 0").fetchall() == (
            [("measured",)] if values else []
        )
