"""Exercise native tuning and checked fields at their harvest and listen entry points."""

import json
import sqlite3
from contextlib import closing
from pathlib import Path

import numpy as np
import pytest

from airsweeper import cli, listen_devices
from airsweeper.channel import Channel
from airsweeper.harvest import decode, events, parse
from airsweeper.model import Candidate, Span
from airsweeper.synth import aviation, generators
from airsweeper.synth.gen2 import query
from airsweeper.synth.scene import Placement, mix, write_scene

_NDB_HZ = 195_123
_CAPTURE_HZ = 186_000  # Outside the NDB range; the tuning, not the capture centre, matters.
_NAV_RATE = 48_000


def _ndb(tone):
    count = _NAV_RATE * 20
    rng = np.random.default_rng(8)
    keyed = aviation._ident(rng, count, tone_hz=tone, identifier="ET")
    return (1 + 0.2 * keyed).astype(np.complex64)


@pytest.mark.parametrize("tone", [400, 1020])
def test_native_ndb_harvest(tmp_path, tone):
    t = np.arange(_NAV_RATE * 20) / _NAV_RATE
    offset = _NDB_HZ - _CAPTURE_HZ
    shifted = _ndb(tone) * np.exp(2j * np.pi * offset * t).astype(np.complex64)
    rng = np.random.default_rng(32)
    noise = (rng.normal(size=t.size) + 1j * rng.normal(size=t.size)).astype(np.complex64)
    captures = tmp_path / "recordings"
    write_scene(captures, "ident", shifted + 0.05 * noise, _CAPTURE_HZ, _NAV_RATE)
    write_scene(captures, "noise", 0.05 * noise, _CAPTURE_HZ, _NAV_RATE)
    assert (
        cli.main(
            [
                "harvest",
                "--retain",
                "--data",
                str(tmp_path),
                "--channel",
                f"{_NDB_HZ}:4000:packet-nav-ident",
                str(captures),
            ]
        )
        == 0
    )
    with closing(sqlite3.connect(tmp_path / "harvest.db")) as db:
        rows = db.execute(
            "SELECT frequency_hz, fields FROM observations WHERE protocol='nav-ident'"
        ).fetchall()
        assert not db.execute("SELECT 1 FROM messages WHERE protocol='nav-ident'").fetchone()
    assert rows, "harvest did not retain the tuned NDB ident"
    ((hz, text),) = rows  # There is no ident in the noise recording.
    row = json.loads(text)["facts"]
    assert hz == _NDB_HZ
    assert (row["variant"], row["certainty"], row["text"]) == ("NDB", "measured", "ET")
    assert {"name": "tone", "unit": "Hz", "value": pytest.approx(tone, abs=0.1)} in row[
        "measurements"
    ]


def test_native_ndb_tuned_calls(tmp_path):
    iq = _ndb(400)
    meta = write_scene(tmp_path, "tuned", iq, _CAPTURE_HZ, _NAV_RATE)
    times = (Span(0, 20),)
    candidate = Candidate(0, _NDB_HZ - 2000, _NDB_HZ + 2000, _NDB_HZ, 20, 25, 1, times)
    channel = Channel(candidate, _NAV_RATE, iq, times, 0.01)
    rows, _ = events.packets(meta, channel, "packet-nav-ident", retain=True)
    assert rows, "direct harvest read did not use the NDB tuning"
    ((kind, row),) = rows
    assert kind == "observations" and row["facts"]["text"] == "ET"
    ((_, _, fields, _, _),) = listen_devices.packets(iq, _NAV_RATE, "nav-ident", hz=_NDB_HZ)
    assert fields["text"] == "ET" and fields["variant"] == "NDB"


def test_native_ax25_sweep(tmp_path, capsys):
    centre, rate = 437_050_000, 96_000
    signal = Placement(generators()["ax25-9600"], centre + 26_000, 30)
    iq = mix([signal], centre, rate, 2, np.random.default_rng(21))
    meta = write_scene(tmp_path, "packet", iq, centre, rate)
    assert cli.main(["cluster-plan", str(tmp_path)]) == 0
    entry = json.loads(capsys.readouterr().out)
    spec = [c for c in entry["channels"] if c.endswith(":packet-ax25")]
    assert spec, "9600-baud sweep finding did not select packet-ax25"
    work = decode.Work(Path(entry["metadata"]), meta, parse(spec), 0, False, tmp_path, True)
    rows, errors, *_ = decode.scan(work, None)
    assert not errors
    frames = [
        row["decoded"]
        for result in rows.values()
        for kind, row in result.output
        if kind == "messages" and row["check"] == "AX.25 FCS and addresses"
    ]
    assert any(
        row["speed"] == 9600
        and row["type"] == "I"
        and row["parties"]
        == [
            {"scheme": "callsign", "role": "sender", "value": "TEST1-1"},
            {"scheme": "callsign", "role": "receiver", "value": "TEST2"},
        ]
        for row in frames
    )


def test_native_gen2_worker(tmp_path):
    centre, rate = 866_900_000, 2_000_000
    plain = query(12.5, "DSB")
    other = query(12.5, "DSB", data="10001101000111011")
    damaged = query(12.5, "DSB", data="10000000000000111", damaged=True)
    iq = np.tile(np.concatenate([plain, other, other, damaged]), 20)
    meta = write_scene(tmp_path, "query", iq, centre, rate)
    spec = parse([f"{centre}:500000:gen2-query"])
    work = decode.Work(tmp_path / "query.sigmf-meta", meta, spec, 0, False, tmp_path, True)
    rows, errors, *_ = decode.scan(work, None)
    assert not errors
    (result,) = rows.values()
    ((kind, event),) = result.output
    assert kind == "observations" and event["classification"] == "checked"
    assert event["facts"]["queries"] == 60
    assert "query_parameters" in event["facts"], "checked Gen2 Query fields were not retained"
    params = event["facts"]["query_parameters"]
    assert len(params) == 2
    assert {(row["dr"], row["m"], row["q"]): row["count"] for row in params} == {
        ("8", 1, 0): 20,
        ("64/3", 4, 11): 40,
    }
