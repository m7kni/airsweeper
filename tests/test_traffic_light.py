"""Synthetic portable light replies through the slotted FSK harvest reader."""

import json

import numpy as np
import pytest

from airsweeper import listen_fields, listen_store
from airsweeper.harvest import decode, parse
from airsweeper.synth import scene
from airsweeper.synth.traffic_light import light

_HZ = 200_000_000
_RATE = 50000


def _recording(seconds):
    return scene.mix([], _HZ, _RATE, seconds, np.random.default_rng(13), noise_rms=0.003, tilt_db=0)


def _harvest(folder, iq):
    meta = scene.write_scene(folder, "test", iq, _HZ, _RATE)
    requests = parse([f"{_HZ}:22000:packet-slotted-fsk"])
    work = decode.Work(
        folder / "test.sigmf-meta", meta, requests, 0, False, folder, True, raise_scan_errors=True
    )
    results, errors, _, _ = decode.scan(work, None)
    assert not errors
    return [row for result in results.values() for kind, row in result.output if kind == "messages"]


def test_light_status(tmp_path):
    iq = _recording(1)
    for i, wave in enumerate(
        [light(aspect=a) for a in (1, 3, 4, 2)]
        + [light(running=False, position=1), light(aspect=7, position=9)],
        1,
    ):
        iq[i * 6000 : i * 6000 + len(wave)] += 0.25 * wave
    rows = _harvest(tmp_path, iq)
    assert all(row["passed"] and row["check"] for row in rows)
    with listen_store.run(tmp_path / "private.db", {}) as (db, run):
        listen_store.write(db, run, tmp_path, [("messages", row) for row in rows])
        saved = db.execute("SELECT * FROM messages ORDER BY id").fetchall()
        assert len(saved) == 6
        fields = db.execute("SELECT raw,fields FROM messages ORDER BY id").fetchall()
        facts = [json.loads(value)["decoded"] for _, value in fields]
        assert [raw.hex() for raw, _ in fields] == [item["frame_hex"] for item in facts]
    for item in facts:
        assert np.isfinite(item.pop("level_db"))
    base = {
        "type": "portable traffic light",
        "mode": "running",
        "site_id": "cafe",
        "flags": 0xA0,
        "data_9_11": "0000",
    }
    expected = [
        dict(base, position_number=8, colour=c, elapsed_s=3.7)
        for c in ("red", "red and amber", "green", "amber")
    ] + [
        dict(base, mode="standby", flags=0x90, position_number=1),
        dict(base, position_number=None),
    ]
    expected[-1].pop("position_number")
    for item, want in zip(facts, expected, strict=True):
        assert set(item) == set(want) | {"frame_hex"}
        assert len(bytes.fromhex(item["frame_hex"])) == 24
        item.pop("frame_hex")
        assert item == want


@pytest.mark.parametrize("fault", [0, 1, "other"])
def test_unprotected_type_bytes_still_keep_the_checked_frame(fault):
    iq = _recording(0.25)
    wave = light(fault=fault)
    iq[500 : 500 + len(wave)] += 0.25 * wave
    [(_, check, row)] = listen_fields.packets(iq, _RATE, "slotted-fsk")
    assert check == "FX919B trellis and sum"
    assert row["type"] == "portable traffic light"
    assert len(bytes.fromhex(row["frame_hex"])) == 24
    if fault == "other":
        assert row["frame_hex"].startswith("7342")


@pytest.mark.parametrize(
    "fault", [2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 23, "reversed", "noise"]
)
def test_reject_bad_status(fault):
    iq = _recording(0.25)
    if fault != "noise":
        wave = light(fault=fault)
        iq[500 : 500 + len(wave)] += 0.25 * (wave.conj() if fault == "reversed" else wave)
    assert not list(listen_fields.packets(iq, _RATE, "slotted-fsk"))


def test_light_across_window(tmp_path):
    iq = _recording(61)
    wave = light(aspect=4)
    start = 60 * _RATE - 500
    iq[start : start + len(wave)] += 0.25 * wave
    (row,) = _harvest(tmp_path, iq)
    assert row["passed"] and row["decoded"]["colour"] == "green"
    (nearby,) = _harvest(tmp_path / "single", iq[59 * _RATE :])
    assert row["sample_offset"] == 59 * _RATE + nearby["sample_offset"]


def test_single_bursts_in_noise():
    # 10 dB in a 15 kHz channel. Each reply stands alone.
    rng = np.random.default_rng(49)
    noise = rng.normal(size=100000) + 1j * rng.normal(size=100000)
    iq = noise * np.sqrt(_RATE / 15000 / 20)
    for i in range(32):
        wave = light(aspect=(1, 3, 4, 2)[i % 4])
        start = 500 + 3000 * i
        iq[start : start + len(wave)] += wave
    rows = list(listen_fields.packets(iq, _RATE, "slotted-fsk"))
    assert len(rows) >= 26
    for delay, check, facts in rows:
        index = round((delay * _RATE - 500) / 3000)
        assert check and facts["colour"] == ("red", "red and amber", "green", "amber")[index % 4]
