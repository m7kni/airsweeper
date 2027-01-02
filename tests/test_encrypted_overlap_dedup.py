"""Overlapping-window deduplication for encrypted and protected frames without storing digests."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from airsweeper import cli, listen_devices, listen_vdlreader
from airsweeper.harvest import decode, events, parse
from airsweeper.listen import control
from airsweeper.listen.recordings import Cut
from airsweeper.sigmf import read_meta
from airsweeper.synth import lora, narrow_voice, scene, srd, vdlreader
from airsweeper.synth.aviation import _odd_parity, _reflected_crc
from tests.test_listen import _tool


def _scan(
    tmp_path: Path,
    iq: np.ndarray,
    rate: int,
    width: int,
    reader: str,
    *,
    retain=True,
    checkpoint=False,
):
    hz = 100_000_000
    scene.write_scene(tmp_path, "invented", iq.astype("c8"), hz, rate)
    meta_path = tmp_path / "invented.sigmf-meta"
    meta = read_meta(meta_path)
    reqs = tuple(parse([f"{hz}:{width}:{reader}"]))
    out_dir = tmp_path / "out"
    out_dir.mkdir(exist_ok=True)
    work = decode.Work(
        meta_path, meta, reqs, 0, False, out_dir, retain=retain, checkpoint=checkpoint
    )
    rows, errors, *_ = decode.scan(work, None)
    assert not errors
    [result] = rows.values()
    return result


@pytest.mark.parametrize("retain", [False, True], ids=["summary", "retained"])
def test_harvest_e9ca_encrypted_frame_across_overlapping_windows(tmp_path, retain):
    """Two repeats in the overlap count twice, not once per window."""
    rate = 2_000_000
    rng = np.random.default_rng(7)
    # 4.5 s recording at 2 MS/s with 120 kHz width gives 4 s cuts overlapping [3.5, 4.0].
    iq = (
        0.01 * (rng.standard_normal(int(4.5 * rate)) + 1j * rng.standard_normal(int(4.5 * rate)))
    ).astype(np.complex64)
    iq[: int(3.0 * rate)] *= 3.0
    frame = scene.resample(srd.homematic_ip(bytes(range(6))), 240_000, rate)
    # Place one frame in the overlap [3.5, 4.0] and a genuine repeat 150 ms later in window 2.
    for at_s in (3.70, 3.85):
        at = int(at_s * rate)
        iq[at : at + len(frame)] += 0.3 * frame

    result = _scan(tmp_path, iq, rate, 120_000, "packet-e9ca", retain=retain)
    assert result.frames == 2, "overlapping cuts doubled the packet count"
    passed = [row for kind, row in result.output if kind == "messages" and row.get("passed")]
    assert len(passed) == (2 if retain else 0)
    if retain:
        assert [row["sample_offset"] / rate for row in passed] == pytest.approx(
            [3.70, 3.85], abs=0.002
        )
    for row in passed:
        decoded = row["decoded"]
        assert decoded["type"] == "Homematic IP" and decoded["body_encrypted"] is True
        assert not {"frame_hex", "body_hex", "check_hex"} & decoded.keys()
        assert not any("digest" in k or "sha" in k or "hash" in k for k in decoded)
        assert not any("digest" in k or "sha" in k or "hash" in k for k in row)


@pytest.mark.parametrize(
    ("retain", "checkpoint"),
    [(True, False), (False, False), (False, True)],
    ids=["retained", "summary", "summary-with-checkpoint"],
)
def test_nxdn_summary_preserves_overlap_counts(tmp_path, retain, checkpoint):
    rate = 240_000
    iq = np.full(round(4.5 * rate), 0.001, dtype=np.complex64)
    service = bytes.fromhex("19 000102 0380 04700b")
    wave = scene.resample(narrow_voice.cac([service], 2400), 48_000, rate)
    # The first two receptions appear in both cuts [0, 4) and [3.5, 4.5).
    # The later repeat appears in the second cut only.
    starts = (3.60, 3.80, 4.20)
    for when in starts:
        at = round(when * rate)
        iq[at : at + len(wave)] += 0.3 * wave

    result = _scan(
        tmp_path, iq, rate, 120_000, "listen-nxdn-data", retain=retain, checkpoint=checkpoint
    )
    assert result.visits == 2
    assert result.frames == len(starts), "overlapping NXDN cuts changed the frame count"
    if retain:
        messages = [item for kind, item in result.output if kind == "messages"]
        received = [event["sample_offset"] / rate for event in messages]
        # The synthesized capture pads 800 samples and anchors CAC after sync and LICH.
        anchor = 800 / 48_000 + 18 / 2400
        assert received == pytest.approx([when + anchor for when in starts], abs=0.002)
        assert all(event["passed"] and event["decoded"]["frame_hex"] for event in messages)
    else:
        assert result.output == [] and result.cuts == []
        assert not list((tmp_path / "out").iterdir()), "private window data reached disk"


def test_nxdn_summary_cli_requires_retain(tmp_path, capsys):
    data = tmp_path / "summary"
    result = cli.main(
        [
            "harvest",
            "--data",
            str(data),
            "--channel",
            "100000000:20000:listen-nxdn-data",
            str(tmp_path),
        ]
    )
    assert result == cli.USAGE
    assert "private channel output requires --retain" in capsys.readouterr().err
    assert not data.exists()


def test_harvest_distinct_packets_jittered_encrypted_and_distinct_close_frames():
    """Encrypted frames jittering by 25 samples deduplicate; distinct or later ones stay separate."""
    enc_a = {
        "layout": "unwhitened length, body, big-endian CRC",
        "variant": "PN9",
        "symbol_rate": 10000.018,
        "body_length": 20,
        "check_hex": "a1b2",
        "length": 23,
        "type": "Homematic IP",
        "body_encrypted": True,
    }
    enc_a_window2 = {**enc_a, "symbol_rate": 10000.025, "check_hex": "0000"}
    enc_b = {**enc_a, "length": 24}
    result = decode.Result()
    overlap = decode.PacketOverlap(2_000_000, "e9ca")
    _collect_cut(overlap, result, 0, 102_000, [(100_000, enc_a)])
    _collect_cut(
        overlap,
        result,
        98_000,
        110_000,
        [(100_025, enc_a_window2), (100_030, enc_b), (105_000, enc_a)],
    )
    result.drop_packet_copies()
    assert result.frames == 3
    assert [(r["sample_offset"], r["decoded"]["length"]) for _, r in result.output] == [
        (100_025, 23),
        (100_030, 24),
        (105_000, 23),
    ]


def _collect_cut(overlap, result, first, stop, reports):
    rows = [
        ("messages", {"decoded": data, "passed": True, "sample_offset": at}) for at, data in reports
    ]
    overlap.reconcile(first, stop, result, rows)
    result.frames += len(rows)
    result.output.extend(rows)


@pytest.mark.parametrize("mode", ["zigbee-subghz", "knx-rf", "lorawan"])
def test_harvest_wide_encrypted_frame_across_overlapping_windows(tmp_path, mode):
    """Secured SUN-FSK, KNX Data Secure and encrypted LoRaWAN in cut overlap count once."""
    rate = 2_000_000
    rng = np.random.default_rng(13)
    # 2.5 s recording with wide rate > 250 kS/s gives 2 s cuts overlapping [1.5, 2.0].
    iq = (
        0.005 * (rng.standard_normal(int(2.5 * rate)) + 1j * rng.standard_normal(int(2.5 * rate)))
    ).astype(np.complex64)
    iq[: int(1.2 * rate)] *= 3.0
    if mode == "zigbee-subghz":
        sec = bytes.fromhex("49 98 11 1234 5678 4200 0d 01020304 03") + bytes(12)
        wave = scene.resample(
            srd.zigbee_burst(np.random.default_rng(4), 35000, 0x904E, checked=True, mac=sec),
            800_000,
            rate,
        )
        width = 300_000
    elif mode == "knx-rf":
        sec = bytes.fromhex("94 1234 5678 e0 03f1 10 010203040506")
        wave = scene.resample(srd.knx(block=sec), 524_288, rate)
        width = 200_000
    else:
        enc = bytes.fromhex("40 01 02 03 04 00 08 00 01 de ad be ef 01 02 03 04")
        wave = scene.resample(lora.packet(list(enc), 7, 125_000, 52), 250_000, rate)
        width = 200_000
    at = int(1.75 * rate)
    iq[at : at + len(wave)] += 0.3 * wave

    result = _scan(tmp_path, iq, rate, width, f"packet-{mode}")
    passed = [row for kind, row in result.output if kind == "messages" and row.get("passed")]
    assert len(passed) == 1
    assert result.frames == 1
    assert "frame_hex" not in passed[0]["decoded"]


def test_harvest_distinct_packets_covers_nxdn_knx_sun_and_vdl2_encrypted():
    """Encrypted NXDN, KNX Data Secure, SUN-FSK and protected OHMA deduplicate by clear headers."""
    cases = {
        "nxdn-data": (
            {
                "type": "short-data-header",
                "opcode": 0x38,
                "source": 21,
                "destination": 23,
                "cipher_type": 1,
                "key_id": 2,
                "encrypted": True,
                "blocks": 1,
                "padding": 3,
                "variant": "facch1",
            },
            {
                "type": "short-data-header",
                "opcode": 0x38,
                "source": 21,
                "destination": 24,
                "cipher_type": 1,
                "key_id": 2,
                "encrypted": True,
                "blocks": 1,
                "padding": 3,
                "variant": "facch1",
            },
        ),
        "knx-rf": (
            {
                "network": "knx-rf",
                "apci": 0x03F1,
                "header_hex": "1844ff030102030405069412345678e003f1",
                "security_control": 0x10,
                "sequence_number": 1,
                "symbol_rate": 32768.0,
            },
            {
                "network": "knx-rf",
                "apci": 0x03F1,
                "header_hex": "1844ff030102030405069412345678e003f1",
                "security_control": 0x10,
                "sequence_number": 2,
                "symbol_rate": 32768.0,
            },
        ),
        "zigbee-subghz": (
            {
                "type": "SUN-FSK PHY header",
                "header_hex": "4998111234567842000d0102030403",
                "mac": {"frame_counter": 0x04030201, "security_level": 5},
                "symbol_rate": 100000.0,
            },
            {
                "type": "SUN-FSK PHY header",
                "header_hex": "4998121234567842000d0202030403",
                "mac": {"frame_counter": 0x04030202, "security_level": 5},
                "symbol_rate": 100000.0,
            },
        ),
        "vdl2": (
            {
                "type": "ACARS",
                "control": 0,
                "parties": [{"scheme": "avlc", "role": "sender", "value": "01020304"}],
                "registration": "TEST1A",
                "label": "H1",
                "block_id": "1",
                "message_number": "M01A",
            },
            {
                "type": "ACARS",
                "control": 2,
                "parties": [{"scheme": "avlc", "role": "sender", "value": "01020304"}],
                "registration": "TEST1A",
                "label": "H1",
                "block_id": "2",
                "message_number": "M02A",
            },
        ),
    }
    for mode, (first, other) in cases.items():
        result = decode.Result()
        overlap = decode.PacketOverlap(2_000_000, mode)
        _collect_cut(overlap, result, 0, 102_000, [(100_000, first)])
        _collect_cut(
            overlap,
            result,
            98_000,
            110_000,
            [(100_025, dict(first)), (100_030, other), (105_000, dict(first))],
        )
        result.drop_packet_copies()
        assert result.frames == 3
        assert [row["sample_offset"] for _, row in result.output] == [100_025, 100_030, 105_000]


def test_listen_devices_seam_deduplicates_jittered_encrypted_frame():
    """In listen_devices._windows, one encrypted frame jittering across a seam yields once."""
    rate = 100_000
    iq = np.zeros(16 * rate, np.complex64)
    enc_a = {
        "type": "Homematic IP",
        "body_encrypted": True,
        "length": 23,
        "body_length": 20,
        "check_hex": "a1b2",
        "variant": "PN9",
    }
    enc_b = {**enc_a, "length": 24, "check_hex": "c3d4"}
    calls = 0

    def fake_read(part, r, mode, **options):
        nonlocal calls
        calls += 1
        if calls == 1:
            # Window 0: [0, 8s) with pad 1s. Emit enc_a 10 samples before the 8s seam.
            yield (8 * r - 10) / r, "CRC-16/CMS", {**enc_a, "symbol_rate": 10000.01}
        else:
            # Window 1: start = 7s. Same enc_a jitters to +15 samples past 8s, plus distinct enc_b
            # nearby (+20 samples) and a real later repeat of enc_a 50 ms later.
            yield (1 * r + 15) / r, "CRC-16/CMS", {**enc_a, "symbol_rate": 10000.04}
            yield (1 * r + 20) / r, "CRC-16/CMS", {**enc_b, "symbol_rate": 10000.02}
            yield (1 * r + 5000) / r, "CRC-16/CMS", {**enc_a, "symbol_rate": 10000.01}

    fake = SimpleNamespace(NAME="listen_srd", VERSION=9, read=fake_read)
    rows = list(listen_devices._windows(iq, rate, "e9ca", "srd", fake))
    assert len(rows) == 3
    assert [row[2]["check_hex"] for row in rows] == ["a1b2", "c3d4", "a1b2"]


def test_listen_control_nxdn_seam_deduplicates_jittered_encrypted_frame(monkeypatch, tmp_path):
    """In listen/control.py, an encrypted NXDN frame jittering across the 4 s seam yields once."""
    rate = 48_000
    iq = np.zeros(8 * rate, np.complex64)
    cut = Cut(
        tmp_path / "inv.iq",
        datetime(2025, 1, 1, tzinfo=UTC),
        rate,
        440_000_000,
        rate,
        "cf32_le",
        1.0,
        0,
        len(iq),
        (),
    )
    enc_a = {
        "type": "short-data-header",
        "opcode": 0x38,
        "source": 21,
        "destination": 23,
        "cipher_type": 1,
        "key_id": 1,
        "encrypted": True,
        "blocks": 1,
        "padding": 3,
        "variant": "facch1",
    }
    enc_b = {**enc_a, "destination": 24}
    calls = 0

    # #1643 AC3: control.read forwards the partials flag to nxdn.frames.
    def fake_frames(bank, *, site_history=None, base_sample=0, owned=None, partials=False):
        nonlocal calls
        calls += 1
        if calls == 1:
            # Window 0: base=0, owned=[0, 4*rate). Place enc_a 4 samples before 4s seam.
            yield (4 * rate - 4) / rate, dict(enc_a)
        else:
            # Window 1: base=3.5*rate, owned=[4*rate, 8*rate). Same enc_a jitters to 4s + 6 samples.
            yield (0.5 * rate + 6) / rate, dict(enc_a)
            yield (0.5 * rate + 10) / rate, dict(enc_b)
            yield (0.5 * rate + 4000) / rate, dict(enc_a)

    monkeypatch.setattr("airsweeper.listen.nxdn.frames", fake_frames)
    batch = control.read(iq, cut, 440_000_000, "nxdn-data")
    assert len(batch.messages) == 3
    assert [m["decoded"]["destination"] for m in batch.messages] == [23, 24, 23]
    assert all("frame_hex" not in m["decoded"] for m in batch.messages)


def test_harvest_short_packets_deduplicates_two_identical_repeats():
    """Both occurrences of a repeated checked frame straddling the overlap survive once."""
    from airsweeper.channel import Channel
    from airsweeper.model import Candidate, Span

    rate = 100_000
    iq = np.zeros(int(2.2 * rate), np.complex64)
    spans = (Span(0.0, 2.2),)
    channel = Channel(Candidate(0, -50_000, 50_000, 0, 10, -20, 1.0, spans), rate, iq, spans, 1e-6)
    calls = 0

    def fake_reader(part, r, mode):
        nonlocal calls
        calls += 1
        if calls == 1:
            yield 1.03, "CRC-16/ARC", {"frame_hex": "4321"}
            yield 1.09, "CRC-16/ARC", {"frame_hex": "4321"}
        elif calls == 2:
            yield 0.0302, "CRC-16/ARC", {"frame_hex": "4321"}
            yield 0.0902, "CRC-16/ARC", {"frame_hex": "4321"}
            yield 0.0903, "CRC-16/ARC", {"frame_hex": "1234"}
            yield 0.50, "CRC-16/ARC", {"frame_hex": "4321"}

    rows = list(events.short_packets(channel, "fhss-23000", fake_reader))
    assert [r[0] for r in rows] == pytest.approx([1.03, 1.09, 1.0903, 1.50])
    assert [r[2]["frame_hex"] for r in rows] == ["4321", "4321", "1234", "4321"]


def test_listen_vdl2_protected_ohma_seam_dedup(monkeypatch, tmp_path):
    """Protected OHMA VDL2 frames jittering across the 2 s reader seam yield once with no frame_hex."""
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setenv("AIRSWEEPER_DECODER_DIR", str(tmp_path / "missing"))
    ohma_text = "OHMAVEVTVA=="
    _tool(
        tmp_path,
        "decode_acars_apps",
        f'print({ohma_text!r}); print(\'{{"ohma": {{"err": 0, "sym_key": [0], "text": "DISCARD"}}}}\')',
    )
    address = bytes.fromhex("04007084 100040b5")
    body = _odd_parity(f"2.TEST1A\x15H11\x02M01AZZ0001{ohma_text}\x03".encode())
    raw = address + b"\x00\xff\xff\x01" + body + _reflected_crc(body, 0, invert=False) + b"\x7f"
    rate = vdlreader.RATE
    iq = np.zeros(4 * rate, np.complex64)
    calls = 0

    def fake_starts(part):
        nonlocal calls
        calls += 1
        if calls == 1:
            # Window 0: left=0, owned [0, 2*rate). Place burst 5 samples before 2s seam.
            yield round((2 * rate - 5) * listen_vdlreader._RATE / rate), 1.0 + 0j
        else:
            # Window 1: left=2*rate - rate//100. Place same burst 5 samples after 2s seam.
            yield round((rate // 100 + 5) * listen_vdlreader._RATE / rate), 1.0 + 0j

    monkeypatch.setattr(listen_vdlreader, "_starts", fake_starts)
    monkeypatch.setattr(listen_vdlreader, "_frames", lambda samples, step, counts: [(0, raw)])
    rows = list(listen_vdlreader.read(iq, rate))
    assert len(rows) == 1
    assert "frame_hex" not in rows[0][2]
    assert "text" not in rows[0][2]


@pytest.mark.parametrize("retain", [False, True], ids=["summary", "retained"])
def test_harvest_cli_e9ca_encrypted_no_bytes_or_digest_in_sqlite(tmp_path, monkeypatch, retain):
    """The CLI counts two invented repeats and never stores their opaque bytes."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("OTEL_SDK_DISABLED", "true")
    rate = 2_000_000
    rng = np.random.default_rng(7)
    iq = (
        0.01 * (rng.standard_normal(int(4.5 * rate)) + 1j * rng.standard_normal(int(4.5 * rate)))
    ).astype(np.complex64)
    iq[: int(3.0 * rate)] *= 3.0
    frame = scene.resample(srd.homematic_ip(bytes(range(6))), 240_000, rate)
    for when in (3.70, 3.85):
        at = int(when * rate)
        iq[at : at + len(frame)] += 0.3 * frame
    hz = 100_000_000
    scene.write_scene(tmp_path, "invented", iq, hz, rate)
    out = tmp_path / "results"
    assert (
        cli.main(
            [
                "harvest",
                "--data",
                str(out),
                "--jobs",
                "1",
                *(["--retain"] if retain else []),
                "--channel",
                f"{hz}:120000:packet-e9ca",
                str(tmp_path / "invented.sigmf-meta"),
            ]
        )
        == 0
    )
    with closing(sqlite3.connect(out / "harvest.db")) as db:
        assert db.execute("SELECT frames FROM harvest WHERE protocol='e9ca'").fetchall() == [(2,)]
        rows = db.execute("SELECT passed, raw, fields FROM messages").fetchall()
    assert len(rows) == (2 if retain else 0)
    for passed, raw, fields_json in rows:
        assert passed == 1 and raw is None
        decoded = json.loads(fields_json)["decoded"]
        assert decoded["type"] == "Homematic IP" and decoded["body_encrypted"] is True
        assert not {"frame_hex", "body_hex", "check_hex"} & decoded.keys()
        assert not any("digest" in k or "sha" in k or "hash" in k for k in decoded)
