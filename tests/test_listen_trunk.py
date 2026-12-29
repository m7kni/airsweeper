"""Synthetic control IQ and invented voice events, without a vocoder or speech."""

import json
import sqlite3
from contextlib import closing
from datetime import timedelta

import numpy as np
import pytest

from airsweeper import cli, listen_store
from airsweeper.listen import decode_channel
from airsweeper.listen.recordings import Cut, utc
from airsweeper.listen_trunk import read_plans
from airsweeper.synth import dmr_data
from airsweeper.synth import trunking as tx
from airsweeper.synth.base import fm

CONTROL = 440_000_000
FIRST = 441_000_000
REPLY = 442_000_000


def _time(second):
    return f"2025-01-01T00:00:{second:02d}Z"


def _control(folder, mode, channel, second, *, peer=31):
    if mode == "dmr-data":
        raw = bytes([0xB1, 0, 0, channel << 4, 0, 0, 31, 0, 0, 24 + second])
        iq = dmr_data.signalling(np.random.default_rng(1), [(3, raw)] * 5)
    elif mode == "p25-data":
        raw = bytes([128, 0, 0, 0, channel, 0, 31, 0, 0, 24 + second])
        head = np.unpackbits(np.frombuffer(raw, np.uint8))
        check = tx.bits_of(tx.crc(head, 0x1021, 16) ^ 65535, 16)
        block = tx.p25_encode(np.concatenate([head, check]))
        iq = tx.p25_iq(np.tile(tx.p25_unit(7, block), 8))
    else:
        called, caller = (peer, 24) if second == 0 else (24, peer)
        word = (1 << 47) | (3 << 40) | (called << 27) | (channel << 15) | (caller << 2)
        gtc = tx.bits_of(word << 16 | tx.mpt_checks(word), 64)
        bits = np.tile(np.concatenate([tx.bits_of(tx.mpt_system_word(123), 64), gtc]), 4)
        tones = np.repeat(np.where(bits, 1200.0, 1800.0), 40)
        iq = fm(1500 * np.sin(2 * np.pi * np.cumsum(tones) / 48000), 48000)
    cut = Cut(folder / mode, utc(_time(second)), 48000, CONTROL, 48000, "ci8", 128, 0, None, ())
    rows = decode_channel(cut, CONTROL, iq, mode, work=folder).messages
    assert any(row["decoded"].get("channel") == channel and row["passed"] for row in rows)
    return [("messages", dict(row, recording=f"control-{second}")) for row in rows]


def _call(mode, second, hz):
    row = {
        "mode": mode,
        "utc": _time(second),
        "seconds": 1,
        "frequency_hz": hz,
        "recording": f"voice-{second}",
        "status": "audio",
    }
    if mode != "nfm":
        row.update(destination="31", source=str(23 + second))
    if mode == "dmr":
        row.update(slot=1)
    return row


def _run(folder, mode, rows):
    path = folder / "listen.db"
    with listen_store.run(path, {}) as (db, run):
        listen_store.write(db, run, folder, rows)
    plan = folder / "plan.json"
    plan.write_text(
        json.dumps(
            [
                {
                    "protocol": mode,
                    "system_id": "demo",
                    "control_hz": CONTROL,
                    "channels": {3: FIRST, 5: REPLY},
                }
            ]
        )
    )
    out = folder / "links.jsonl"
    assert (
        cli.main(
            [
                "listen",
                "conversations",
                "--database",
                str(path),
                "--trunk-map",
                str(plan),
                "--output",
                str(out),
            ]
        )
        == 0
    )
    return [json.loads(line) for line in out.read_text().splitlines()]


@pytest.mark.parametrize(
    "control,voice", [("dmr-data", "dmr"), ("p25-data", "p25"), ("mpt", "nfm")]
)
def test_trunk_reply(tmp_path, control, voice):
    # Import in reverse order. A late call on the first channel has no fresh grant.
    rows = [("calls", _call(voice, t, hz)) for t, hz in [(1, FIRST), (3, REPLY), (5, FIRST)]]
    rows += _control(tmp_path, control, 5, 2) + _control(tmp_path, control, 3, 0)
    links = _run(tmp_path, control, rows)
    with closing(sqlite3.connect(tmp_path / "listen.db")) as db:
        keys = [r[0] for r in db.execute("SELECT event_key FROM calls ORDER BY utc")]
        members = db.execute("""SELECT conversation,call,uncertain FROM conversation_members
            JOIN conversations ON conversations.id=conversation ORDER BY call""").fetchall()
    assert members == [(keys[0], 1, 1), (keys[0], 2, 1), (keys[2], 3, 1)]
    assert [item["event_key"] for item in links] == keys[:2]
    assert [item["system_id"] for item in links] == ["demo", "demo"]
    assert links[0]["call_id"] == links[1]["call_id"] == keys[0]


@pytest.mark.parametrize(
    "change",
    [
        {"slot": 2},
        {"destination": "32"},
        {"group": False},
        {"call_id": "native"},
        {"frequency_hz": REPLY},
        {"source": "25"},
        {"utc": _time(3)},
    ],
)
def test_trunk_conflict(tmp_path, change):
    call = _call("dmr", 1, FIRST) | change
    rows = _control(tmp_path, "dmr-data", 3, 0)
    assert _run(tmp_path, "dmr-data", [*rows, ("calls", call)]) == []


@pytest.mark.parametrize("delay_us", [-1, 0, 1_999_999, 2_000_000])
def test_trunk_grant_window(tmp_path, delay_us):
    # Keep one assignment so a repeat cannot extend the two-second window.
    grant = next(
        row
        for _, row in _control(tmp_path, "mpt", 3, 0)
        if row["passed"] and row["decoded"].get("channel") == 3
    )
    start = utc(grant["utc"]) + timedelta(microseconds=delay_us)
    call = _call("nfm", 1, FIRST) | {"utc": start.isoformat()}
    links = _run(tmp_path, "mpt", [("messages", grant), ("calls", call)])
    if 0 <= delay_us < 2_000_000:
        [link] = links
        assert link["system_id"] == "demo"
        assert link["call_id"] == link["event_key"]
    else:
        assert links == []


def test_trunk_reassignment_and_future_grant(tmp_path):
    rows = _control(tmp_path, "mpt", 3, 0)
    # A second, incompatible assignment before the voice starts makes this ambiguous.
    for kind, other in _control(tmp_path, "mpt", 3, 0, peer=42):
        rows.append((kind, dict(other, recording="other")))
    rows += _control(tmp_path, "mpt", 5, 2)
    rows += [("calls", _call("nfm", 1, hz)) for hz in (FIRST, REPLY)]
    assert _run(tmp_path, "mpt", rows) == []


def test_trunk_default_rebuild_preserves_original_calls(tmp_path):
    rows = _control(tmp_path, "p25-data", 3, 0) + _control(tmp_path, "p25-data", 5, 2)
    rows += [("calls", _call("p25", t, hz)) for t, hz in [(1, FIRST), (3, REPLY)]]
    assert len(_run(tmp_path, "p25-data", rows)) == 2
    path = tmp_path / "listen.db"
    assert cli.main(["listen", "conversations", "--database", str(path)]) == 0
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT count(*) FROM conversations").fetchone() == (2,)
        assert db.execute("SELECT count(*) FROM messages").fetchone() == (len(rows) - 2,)
        for (raw,) in db.execute("SELECT fields FROM calls"):
            assert {"system_id", "call_id"}.isdisjoint(json.loads(raw))


def test_trunk_duplicate_map_rejected_before_export(tmp_path):
    path = tmp_path / "listen.db"
    with listen_store.run(path, {}):
        pass
    out = tmp_path / "links.jsonl"
    plan = tmp_path / "map.json"
    plan.write_text(
        '[{"protocol":"mpt","system_id":"demo","control_hz":440000000,'
        '"channels":{"3":441000000,"3":442000000}}]'
    )
    with pytest.raises(SystemExit, match="2"):
        cli.main(
            [
                "listen",
                "conversations",
                "--database",
                str(path),
                "--trunk-map",
                str(plan),
                "--output",
                str(out),
            ]
        )
    assert not out.exists()


@pytest.mark.parametrize(
    "control,voice", [("dmr-data", "dmr"), ("p25-data", "p25"), ("mpt", "nfm")]
)
def test_measured_frequencies(tmp_path, control, voice):
    rows = _control(tmp_path, control, 3, 0)
    for _, row in rows:
        row["frequency_hz"] = CONTROL + 2000
    rows.append(("calls", _call(voice, 1, FIRST - 2000)))
    [link] = _run(tmp_path, control, rows)
    assert link["system_id"] == "demo"


def test_control_copies_and_different_parties(tmp_path):
    rows = []
    for second, channel, peer in [(0, 3, 31), (2, 5, 31), (4, 3, 32)]:
        for kind, row in _control(tmp_path, "mpt", channel, second, peer=peer):
            for offset in (-600, 900):
                rows.append((kind, dict(row, frequency_hz=CONTROL + offset)))
        rows.append(("calls", _call("nfm", second + 1, FIRST if channel == 3 else REPLY)))
    first, reply, other = _run(tmp_path, "mpt", rows)
    assert first["call_id"] == reply["call_id"] == first["event_key"]
    assert other["call_id"] == other["event_key"] != first["call_id"]


@pytest.mark.parametrize("lead_us", [80_000, 80_001, -1_999_999, -2_000_000])
def test_carrier_onset_with_audio_padding(tmp_path, lead_us):
    grant = next(
        row for _, row in _control(tmp_path, "mpt", 3, 3) if row["decoded"].get("channel") == 3
    )
    onset = utc(grant["utc"]) - timedelta(microseconds=lead_us)
    call = _call("nfm", 1, FIRST) | {
        "utc": (onset - timedelta(milliseconds=80)).isoformat(),
        "onset_utc": onset.isoformat(),
    }
    links = _run(tmp_path, "mpt", [("messages", grant), ("calls", call)])
    assert [link["system_id"] for link in links] == (
        ["demo"] if -2_000_000 < lead_us <= 80_000 else []
    )


@pytest.mark.parametrize("offset", [0, 4000])
def test_overlapping_traffic_channels(tmp_path, offset):
    plan = tmp_path / "plan.json"
    plan.write_text(
        json.dumps(
            [
                {
                    "protocol": "mpt",
                    "system_id": "demo",
                    "control_hz": CONTROL,
                    "channels": {3: FIRST, 5: FIRST + offset},
                }
            ]
        )
    )
    with pytest.raises(ValueError, match="spacing"):
        read_plans(plan)


@pytest.mark.parametrize("control_offset,voice_offset", [(2001, 0), (0, -2001)])
def test_off_channel(tmp_path, control_offset, voice_offset):
    rows = _control(tmp_path, "mpt", 3, 0)
    for _, row in rows:
        row["frequency_hz"] = CONTROL + control_offset
    rows.append(("calls", _call("nfm", 1, FIRST + voice_offset)))
    assert _run(tmp_path, "mpt", rows) == []


def test_mpt_lookahead_cannot_supply_a_future_digital_grant(tmp_path):
    rows = _control(tmp_path, "dmr-data", 3, 0)
    grant = next(row for _, row in rows if row["decoded"].get("channel") == 3)
    start = utc(grant["utc"]) - timedelta(milliseconds=50)
    analogue = _call("nfm", 0, REPLY) | {"utc": start.isoformat(), "onset_utc": start.isoformat()}
    digital = _call("dmr", 1, FIRST) | {"utc": (start + timedelta(milliseconds=10)).isoformat()}
    assert (
        _run(tmp_path, "dmr-data", [("messages", grant), ("calls", analogue), ("calls", digital)])
        == []
    )


def test_conflicting_measured_controls(tmp_path):
    rows = _control(tmp_path, "mpt", 3, 0)
    for kind, row in _control(tmp_path, "mpt", 3, 0, peer=32):
        rows.append((kind, dict(row, frequency_hz=CONTROL + 500)))
    assert _run(tmp_path, "mpt", [*rows, ("calls", _call("nfm", 1, FIRST))]) == []
