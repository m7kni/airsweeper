"""A neighbouring tuning supplies context, never a payload check."""

import json
import sqlite3
from contextlib import closing

import numpy as np
import pytest

from airsweeper.cli import main
from airsweeper.harvest import decode, parse
from airsweeper.synth import fourfsk, paging, trunking
from airsweeper.synth.base import fm
from airsweeper.synth.scene import mix, resample, write_scene

RATE = 200_000
CENTRE = 400_000_000
HZ = CENTRE + 30_000


def _slot(rng, *, broken=False):
    info = trunking.aloha(rng)
    if broken:
        info[-1] ^= 1
    return fourfsk.dmr_iq(fourfsk.dmr_data(fourfsk.CSBK, info, fourfsk.BS_DATA))


def _add(iq, wave, at, hz, strength=0.1):
    start = round(at * RATE)
    wave = resample(wave, 48_000, RATE)
    turn = np.exp(2j * np.pi * (hz - CENTRE) * np.arange(len(wave)) / RATE)
    iq[start : start + len(wave)] += strength * wave * turn


def _record(folder, rng, *, offset=200, neighbour=False):
    iq = mix([], CENTRE, RATE, 0.4, rng)
    _add(iq, _slot(rng), 0.1, HZ + offset)
    _add(iq, _slot(rng, broken=True), 0.25, HZ + offset)
    if neighbour:
        _add(iq, _slot(rng, broken=True), 0.1, HZ + 8800, 0.25)
    return write_scene(folder, "slots", iq, CENTRE, RATE)


def test_checked_control_slot_explains_only_the_matching_burst(tmp_path):
    _record(tmp_path, np.random.default_rng(1))
    peer = HZ + 1000
    args = ["harvest", "--data", str(tmp_path), "--retain", "--channel", f"{HZ}:15000:packet-dmr"]
    assert main([*args, "--channel", f"{peer}:12500:observe", str(tmp_path)]) == 0
    with closing(sqlite3.connect(tmp_path / "harvest.db")) as db:
        [(sync,)] = db.execute("select sample_offset from messages where passed=1")
        assert sync / RATE == pytest.approx(0.11125, abs=0.0002)
        heard, later = [
            json.loads(fields)
            for (fields,) in db.execute(
                "select fields from observations where frequency_hz=? order by sample_offset",
                (peer,),
            )
        ]
    assert heard["mode"] == later["mode"] == "unknown"
    assert "passed" not in heard and "check" not in heard
    assert not later["facts"].get("association")
    link = heard["facts"]["association"]
    assert link["protocol"] == "dmr" and link["certainty"] == "likely"
    assert link["frequency_hz"] == HZ and link["sample_offset"] == sync
    assert link["overlap_samples"] / RATE == pytest.approx(0.027, abs=0.001)
    assert link["agreement"] > 0.9 and "slot" in link["reason"]
    assert "decoded" not in link and "source" not in link


def test_resume_before_join_keeps_last_pass_and_dmr_link(tmp_path, monkeypatch):
    from airsweeper.harvest import association, stream

    meta = _record(tmp_path, np.random.default_rng(1))
    channels = parse([f"{HZ}:15000:packet-dmr", f"{HZ + 1000}:12500:observe"])
    work = decode.Work(
        tmp_path / "slots.sigmf-meta",
        meta,
        channels,
        0,
        False,
        tmp_path,
        True,
        checkpoint=True,
        raise_scan_errors=True,
    )
    # Put the reader and the unknown burst on different passes.
    groups = [{r.tuning: 50_000} for r in channels]
    monkeypatch.setattr(decode, "channel_passes", lambda requests, rate: groups)

    def interrupt(*args):
        raise InterruptedError("before join")

    with monkeypatch.context() as patch:
        patch.setattr(association.Neighbours, "join", interrupt)
        with pytest.raises(InterruptedError, match="before join"):
            decode.scan(work, None)

    def refuse(*args, **kwargs):
        pytest.fail("completed bank read again before join")

    monkeypatch.setattr(stream, "sequential_blocks", refuse)
    rows, errors, _, _ = decode.scan(work, None)
    assert not errors
    first, later = [item for kind, item in rows[channels[1], 0].output if kind == "observations"]
    link = first["facts"]["association"]
    assert link["frequency_hz"] == HZ and link["protocol"] == "dmr" and link["agreement"] > 0.9
    assert not later["facts"].get("association")


def _scan(folder, meta, channels, *, checked=True):
    plan = parse(channels)
    path = folder / (meta.name + ".sigmf-meta")
    result, errors, _, _ = decode.scan(
        decode.Work(path, meta, plan, 0, False, folder, True, raise_scan_errors=True), None
    )
    assert not errors
    rows = [event for row in result.values() for event in row.output]
    assert any(kind == "messages" and item["passed"] for kind, item in rows) is checked
    return [item for kind, item in rows if kind == "observations" and item["mode"] == "unknown"]


@pytest.mark.parametrize("shift,width", [(3125, 15000), (6250, 15000), (1000, 25000)])
def test_no_bridge_to_adjacent_or_wide_tuning(tmp_path, shift, width):
    meta = _record(tmp_path, np.random.default_rng(2))
    signals = _scan(tmp_path, meta, [f"{HZ}:15000:packet-dmr", f"{HZ + shift}:{width}:observe"])
    peer = [s for s in signals if s["frequency_hz"] == HZ + shift]
    assert peer and not any(s["facts"].get("association") for s in peer)


def test_other_transmitter_in_the_overlapping_filter(tmp_path):
    meta = _record(tmp_path, np.random.default_rng(3), neighbour=True)
    signals = _scan(tmp_path, meta, [f"{HZ}:9500:packet-dmr", f"{HZ + 2200}:15000:observe"])
    peer = [s for s in signals if s["frequency_hz"] == HZ + 2200]
    assert peer and not any(s["facts"].get("association") for s in peer)


@pytest.mark.parametrize("damaged_word", [None, 0, 40], ids=["clean", "biw", "filler"])
def test_flex_needs_the_checked_phase_at_this_marker(tmp_path, monkeypatch, damaged_word):
    # Keep sync and FIW intact. A failed BIW cannot name a page, while failed
    # filler leaves a checked page but cannot corroborate the whole trace.
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.delenv("AIRSWEEPER_DECODER_DIR", raising=False)
    rng = np.random.default_rng(4)
    iq = mix([], CENTRE, RATE, 2.2, rng)
    wave = paging._flex_frame(rng, 0x78F3, 1, 2)
    if damaged_word is not None:
        rate = paging.RATE
        first = round(0.115 * rate)
        for bit in range(3):
            symbol = damaged_word // 8 * 256 + bit * 8 + damaged_word % 8
            start = first + symbol * (rate // 1600)
            wave[start : start + rate // 1600] *= -1
    _add(iq, fm(wave, paging.RATE), 0.1, HZ + 100)
    meta = write_scene(tmp_path, "page", iq, CENTRE, RATE)
    signals = _scan(
        tmp_path,
        meta,
        [f"{HZ}:16000:packet-flex", f"{HZ - 500}:16000:observe"],
        checked=damaged_word != 0,
    )
    [peer] = [s for s in signals if s["frequency_hz"] == HZ - 500]
    link = peer["facts"].get("association")
    if damaged_word is None:
        assert link and link["protocol"] == "flex" and link["certainty"] == "likely"
        assert link["sample_offset"] / RATE == pytest.approx(0.13, abs=0.001)
        assert link["overlap_samples"] > RATE * 1.75
        assert "frame" in link["reason"] and paging.TEXT not in json.dumps(peer)
    else:
        assert not link


def test_five_ms_needs_the_same_modulation_inside_the_checked_symbols(tmp_path):
    from airsweeper.harvest.association import Neighbours
    from airsweeper.harvest.stream import windows

    meta = _record(tmp_path, np.random.default_rng(6))
    path = tmp_path / "slots.sigmf-meta"
    plan = parse([f"{HZ}:15000:packet-dmr", f"{HZ - 900}:12500:observe"])
    work = decode.Work(path, meta, plan, 0, False, tmp_path, True)
    rows, errors, _, _ = decode.scan(work, None)
    assert not errors
    checked, nearby = plan
    [message] = [e for e in rows[checked, 0].output if e[0] == "messages"]
    peer = rows[nearby, 0]
    burst = peer.output[0][1]

    def fragment(start):
        return "observations", dict(
            burst, facts={}, sample_offset=round(start * RATE), length_samples=RATE // 200
        )

    # Use the measured channel in both directions. Only the middle fragment
    # falls inside the slot. There is no rounding margin for an attribution.
    peer.output = [fragment(t) for t in (0.095, 0.11, 0.125)]
    links = Neighbours(work)
    for _, tune, cut, _ in windows(path, meta, {r.tuning for r in plan}):
        links.hear(tune, cut, 0)
    links.join(rows)
    early, middle, late = [r["facts"].get("association") for _, r in peer.output]
    assert not early and not late
    assert middle["sample_offset"] == message[1]["sample_offset"]
    assert middle["overlap_samples"] == RATE // 200

    # A checked row without its own trace or with a different time basis
    # cannot be used to explain the same fragment.
    peer.output = [fragment(0.11)]
    Neighbours(work).join(rows)
    assert not peer.output[0][1]["facts"].get("association")
    for changed in ({"passed": False}, {"timing": "window"}, {"decoded": {"kind": "CACH"}}):
        rows[checked, 0].output = [("messages", {**message[1], **changed})]
        links.join(rows)
        assert not peer.output[0][1]["facts"].get("association")


def test_replacing_a_checked_reader_with_no_hits_withdraws_the_link(tmp_path):
    from dataclasses import replace

    from airsweeper.harvest import store

    _record(tmp_path, np.random.default_rng(7))
    plan = parse([f"{HZ - 500}:15000:observe", f"{HZ}:15000:packet-dmr"])
    with store.connect(tmp_path, {}) as (db, run):
        work = store.claim(
            db, tmp_path / "slots.sigmf-meta", plan, 0, False, False, tmp_path, True, False
        )
        assert work
        rows, errors, duration, digest = decode.scan(work, None)
        assert not errors
        store.finish(db, run, work, rows, errors, duration, digest)
        count = "select count(*) from observations where json_extract(fields, '$.facts.association') is not null"
        assert db.execute(count).fetchone()[0] == 1
        only = replace(work, requests=(plan[1],))
        store.finish(db, run, only, {(plan[1], 0): decode.Result()}, {}, duration, digest)
        assert db.execute("select count(*) from messages").fetchone()[0] == 0
        assert db.execute(count).fetchone()[0] == 0
