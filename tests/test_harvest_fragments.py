"""A fragment supplies evidence only for the symbols it contains."""

import json
import sqlite3
from contextlib import closing

import numpy as np
import pytest

from airsweeper.cli import main
from airsweeper.harvest import decode, parse
from airsweeper.synth import fourfsk, paging, trunking
from airsweeper.synth.base import fm
from airsweeper.synth.scene import mix, write_scene
from tests.test_harvest_associations import CENTRE, HZ, RATE, _add, _slot


def _observe(folder, rng, waves):
    iq = mix([], CENTRE, RATE, len(waves) * 0.4, rng, noise_rms=0.004)
    for i, wave in enumerate(waves):
        _add(iq, wave, i * 0.4 + 0.05, HZ + 450)
    meta = write_scene(folder, "pieces", iq, CENTRE, RATE)
    plan = parse([f"{HZ}:15000:observe"])
    work = decode.Work(folder / "pieces.sigmf-meta", meta, plan, 0, False, folder, True)
    results, errors, _, _ = decode.scan(work, None)
    assert not errors
    rows = results[plan[0], 0].output
    assert all(
        k == "observations" and r["mode"] == "unknown" and "passed" not in r for k, r in rows
    )
    assert len(rows) == len(waves)
    return [r["facts"].get("fragment") for _, r in rows]


def test_exact_five_ms_and_other_parts_of_the_same_slot(tmp_path):
    rng = np.random.default_rng(11)
    slot = _slot(rng)
    sync = slot[535:775]
    other = slot[90:330]
    heard, missed, inverted = _observe(tmp_path, rng, [sync, other, sync.conj()])
    assert heard and heard["protocol"] == "dmr" and heard["certainty"] == "likely"
    assert heard["symbols"] == 24 and heard["symbol_rate"] == 4800
    assert "slot_type" not in heard
    assert "sync" in heard["reason"] and "control" in heard["reason"]
    for piece in (missed, inverted):
        assert "protocol" not in piece and "reason" in piece


def test_slot_type_can_indicate_control_but_cannot_certify_a_damaged_block(tmp_path):
    rng = np.random.default_rng(12)
    iq = mix([], CENTRE, RATE, 0.2, rng)
    _add(iq, _slot(rng, broken=True), 0.05, HZ - 300)
    write_scene(tmp_path, "broken", iq, CENTRE, RATE)
    args = ["harvest", "--data", str(tmp_path), "--retain", "--channel", f"{HZ}:15000:packet-dmr"]
    assert main([*args, str(tmp_path)]) == 0
    with closing(sqlite3.connect(tmp_path / "harvest.db")) as db:
        [(protocol, fields)] = db.execute("select protocol,fields from observations")
        assert protocol == "unknown" and db.execute("select count(*) from messages").fetchone() == (
            0,
        )
        assert db.execute("select frames,checked_words from result").fetchone() == (0, 0)
        piece = json.loads(fields)["facts"]["fragment"]
        assert piece["certainty"] == "likely" and piece["slot_type"] == 3
        assert piece["protocol"] == "dmr" and "CRC" in piece["reason"]


def test_no_control_claim_from_a_valid_idle_slot(tmp_path):
    rng = np.random.default_rng(13)
    control = fourfsk.dmr_data(fourfsk.CSBK, trunking.aloha(rng), fourfsk.BS_DATA)
    idle = fourfsk.dmr_data(fourfsk.DATA_IDLE, fourfsk.IDLE, fourfsk.BS_DATA)
    items = _observe(tmp_path, rng, [fourfsk.dmr_iq(bits)[450:870] for bits in (control, idle)])
    assert [item["slot_type"] for item in items] == [3, 9]
    assert all(item["certainty"] == "likely" for item in items)


@pytest.mark.parametrize("mode", [0x78F3, 0x215F])
def test_flex_needs_more_than_an_eight_symbol_cut_or_a_damaged_header(tmp_path, mode):
    rng = np.random.default_rng(14)
    head = paging._flex_frame(rng, mode, 1, 2)[: 160 * 30]
    bad = head.copy()
    bad[120 * 30 : 124 * 30] *= -1
    good, short, damaged = _observe(
        tmp_path, rng, [fm(wave, paging.RATE) for wave in (head, head[:240], bad)]
    )
    assert good["protocol"] == "flex" and good["certainty"] == "likely"
    assert good["symbol_rate"] == (1600 if mode == 0x78F3 else 3200)
    assert "frame information" in good["reason"] and "page" in good["reason"]
    assert "protocol" not in short and "reason" in short
    assert not damaged or "protocol" not in damaged


def test_five_milliseconds_at_eof_have_no_room_for_slot_type(tmp_path):
    rng = np.random.default_rng(37)
    iq = mix([], CENTRE, RATE, 0.005, rng, noise_rms=0.001)
    _add(iq, _slot(rng)[535:775], 0, HZ - 180)
    meta = write_scene(tmp_path, "sync", iq, CENTRE, RATE)
    plan = parse([f"{HZ}:12500:packet-dmr"])
    work = decode.Work(tmp_path / "sync.sigmf-meta", meta, plan, 0, False, tmp_path, True)
    rows, errors, _, _ = decode.scan(work, None)
    assert not errors
    [(kind, row)] = rows[plan[0], 0].output
    assert kind == "observations" and row["mode"] == "unknown"
    assert row["length_samples"] == RATE // 200
    piece = row["facts"]["fragment"]
    assert piece["protocol"] == "dmr" and piece["certainty"] == "likely"
    assert "slot_type" not in piece


def test_neighbouring_header_seen_at_the_edge_cannot_supply_a_name(tmp_path):
    rng = np.random.default_rng(19)
    iq = mix([], CENTRE, RATE, 0.2, rng, noise_rms=0.001)
    header = paging._flex_frame(rng, 0x78F3, 1, 2)[: 160 * 30]
    _add(iq, fm(header, paging.RATE), 0.05, HZ + 3250)
    meta = write_scene(tmp_path, "edge", iq, CENTRE, RATE)
    plan = parse([f"{HZ}:18000:observe"])
    work = decode.Work(tmp_path / "edge.sigmf-meta", meta, plan, 0, False, tmp_path, True)
    rows, errors, _, _ = decode.scan(work, None)
    assert not errors
    [(kind, row)] = rows[plan[0], 0].output
    assert kind == "observations" and row["mode"] == "unknown"
    assert not row["facts"].get("fragment", {}).get("protocol")


def test_replay_cannot_inherit_a_control_slot_from_a_previous_read(tmp_path):
    from airsweeper.harvest import store

    rng = np.random.default_rng(70)
    iq = mix([], CENTRE, RATE, 0.2, rng)
    _add(iq, _slot(rng, broken=True), 0.05, HZ)
    write_scene(tmp_path, "replay", iq, CENTRE, RATE)
    plan = parse([f"{HZ}:15000:observe"])
    with store.connect(tmp_path, {}) as (db, run):
        work = store.claim(
            db, tmp_path / "replay.sigmf-meta", plan, 0, False, False, tmp_path, True, False
        )
        assert work
        rows, errors, duration, digest = decode.scan(work, None)
        assert not errors
        store.finish(db, run, work, rows, errors, duration, digest)
        [(_, observation)] = rows[plan[0], 0].output
        assert observation["facts"]["fragment"]["slot_type"] == 3
        # A later read at this onset has no complete sync word.
        observation["facts"] = {"fragment": {"reason": "Incomplete"}}
        store.finish(db, run, work, rows, errors, duration, digest)
        [(fields,)] = db.execute("select fields from observations")
        assert json.loads(fields)["facts"]["fragment"] == {"reason": "Incomplete"}
