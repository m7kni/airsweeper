"""Explicit packet reader entry points, exercised only on invented IQ."""

import binascii
from dataclasses import replace
from datetime import UTC, datetime

import numpy as np
import pytest
from scipy.signal import resample_poly

from airsweeper import listen, listen_mains, listen_navtex, listen_search
from airsweeper.detectors.base import Context
from airsweeper.harvest import decode, events, parse
from airsweeper.harvest.stream import Tuning, windows
from airsweeper.listen.recordings import Cut
from airsweeper.synth import mains, navtex
from airsweeper.synth.base import fm
from airsweeper.synth.scene import write_scene
from tests.detectors.test_dvbt2_l1 import _signal as t2_signal


def _bulletin(long: bool, *, damage=""):
    # CCIR 476 DX/RX slots. The four slots separating the two copies are
    # meaningful, even when this fixture deliberately breaks one copy.
    cr, lf, letters, figures = 0x78, 0x6C, 0x5A, 0x36
    words = [0x63, 0x1D, 0x63, 0x1D, 0x5C, 0x3A, 0x56, figures, 0x2D, 0x56, letters, cr, lf]
    # TEST 5-3, then (for the long recording) enough traffic to span 20 s.
    line = [0x74, 0x56, 0x4B, 0x74, 0x5C, figures, 0x74, 0x47, 0x56, letters]
    words += line
    if long:
        words += [cr, lf] + [0x65] * 165
    words += [cr, lf, *[0x59] * 4, cr, lf]
    sent = [0x66, 0x0F] * 10
    for i, word in enumerate(words):
        sent.extend((word, words[i - 2] if i > 1 else 0x0F))
    sent.extend((0x66, words[-2], 0x66, words[-1], 0x66, 0x0F))
    if damage in ("repair", "no-copy", "conflict"):
        sent[46] ^= 0x02 if damage != "conflict" else 0x06
        if damage == "no-copy":
            sent[51] ^= 0x02
    elif damage == "truncated":
        sent = sent[:-14]
    bits = (np.asarray(sent)[:, None] >> np.arange(7) & 1).ravel()
    wave = fm(np.repeat(np.where(bits, -85, 85) + 21, navtex.RATE // 100), navtex.RATE)
    return np.pad(wave, (navtex.RATE // 3, navtex.RATE // 4))


@pytest.mark.parametrize(("frequency", "long"), [(518_000, False), (490_000, True)])
def test_navtex_explicit_channel_and_long_cut(tmp_path, frequency, long):
    # Tune a real harvest cut from invented SigMF, not an already centred array.
    iq = _bulletin(long, damage="repair")
    centre = frequency + 850
    time = np.arange(len(iq)) / navtex.RATE
    recorded = (iq * np.exp(2j * np.pi * (frequency - centre) * time)).astype("c8")
    meta = write_scene(tmp_path, "bulletin", recorded, centre, navtex.RATE)
    path = tmp_path / "bulletin.sigmf-meta"
    cuts = windows(path, meta, {Tuning(frequency, 1200)})
    [(delay, check, result)] = [
        row for _, _, cut, _ in cuts for row in listen_navtex.read(cut.iq, cut.rate_hz, "navtex")
    ]
    assert check and delay == pytest.approx(1 / 3 + 1.4, abs=0.015)
    expected_hex = bytes.fromhex("631d631d5c3a56362d565a786c74564b745c367447565a")
    if long:
        expected_hex += b"\x78\x6c" + b"\x65" * 165
    assert result.pop("frame_hex") == expected_hex.hex()
    assert result.pop("layout") == (
        "NAVTEX heading and body, one CCIR 476 seven-bit word per octet"
    )
    assert result == {
        "b1_station": "X",
        "b2_subject": "E",
        "serial": "03",
        "text": "TEST 5-3" + ("\n" + "L" * 165 if long else ""),
        "duration_s": pytest.approx(27.72 if long else 4.34, abs=0.14),
        "parties": [{"role": "sender", "scheme": "navtex", "value": "X"}],
    }


@pytest.mark.parametrize("damage", ["no-copy", "conflict", "truncated", "noise"])
def test_navtex_withholds_damaged_bulletin(damage):
    iq = _bulletin(False, damage=damage)
    if damage == "noise":
        rng = np.random.default_rng(123)
        iq = (rng.normal(size=iq.size) + 1j * rng.normal(size=iq.size)).astype("c8")
    assert not list(listen_navtex.read(iq, navtex.RATE, "navtex"))


def _energy(length: int, *, bad=False, unrelated=False):
    data = bytearray(length + 1)
    data[0] = length
    if length == 30:
        data[2:4] = b"\x10\x35" if not unrelated else b"\x10\x95"
        data[6:10] = b"\x21\x43\x65\x00"
        data[10:12] = (4997).to_bytes(2, "little")
        data[26:28] = (2302).to_bytes(2, "little")
    if length == 61:
        for index, value in enumerate((2302, 2298, 2315, 5003)):
            data[36 + 2 * index : 38 + 2 * index] = value.to_bytes(2, "little")
    frame = bytes([length]) + bytes(byte ^ (127 - i) for i, byte in enumerate(data) if i)
    check = binascii.crc_hqx(frame, 0x1D0F) ^ (0xFFFF if not bad else 0xFFFE)
    packet = b"\xaa\xaa\xaa\x69\x81\x7e\x96" + frame + check.to_bytes(2, "big") + b"\x55" * 8
    bits = np.unpackbits(np.frombuffer(packet, dtype=np.uint8))
    at = np.arange(len(bits) * 417 // 50) * 50 // 417
    return np.pad(fm(np.where(bits[at], 38_400.0, -38_400.0), mains.RATE), 1000), frame


@pytest.mark.parametrize("length", [30, 34, 38, 56, 61])
def test_mains_checked_wire_data_and_documented_fields(length):
    iq, frame = _energy(length)
    [(_, check, item)] = list(listen_mains.read(iq, mains.RATE, "mains-energy"))
    assert check == "myenergi CRC-16" and item["frame_hex"] == frame.hex()
    assert item["frame_length"] == length
    if length == 30:
        assert item["parties"] == [{"role": "device", "scheme": "mains-energy", "value": "6636321"}]
        assert item["device_type"] == "eddi"
        assert item["measurements"] == [
            {"name": "frequency", "value": 49.97, "unit": "Hz"},
            {"name": "voltage", "value": 230.2, "unit": "V"},
        ]
    elif length == 61:
        assert item["measurements"] == [
            {"name": "voltage_1", "value": 230.2, "unit": "V"},
            {"name": "voltage_2", "value": 229.8, "unit": "V"},
            {"name": "voltage_3", "value": 231.5, "unit": "V"},
            {"name": "frequency", "value": 50.03, "unit": "Hz"},
        ]
        assert "parties" not in item
    else:
        assert not ({"parties", "measurements", "device_type"} & item.keys())


def _equal_energy(onsets):
    wave, frame = _energy(30)
    rate = mains.RATE
    samples = np.zeros(round(onsets[-1] * rate) + len(wave), dtype=np.complex64)
    for onset in onsets:
        first = round(onset * rate) - 1000  # Leading silence in _energy is not part of the burst.
        samples[first : first + len(wave)] += wave
    return samples, frame


@pytest.mark.parametrize(
    ("onsets", "count"),
    [((0.113, 0.125), 2), ((0.998, 1.010), 2), (tuple(0.1 + 0.012 * i for i in range(20)), 16)],
    ids=["one-window", "reader-seam", "bounded"],
)
def test_mains_equal_transmissions_are_distinct(onsets, count):
    iq, frame = _equal_energy(onsets)
    rows = list(listen_mains.read(iq, mains.RATE, "mains-energy"))
    assert len(rows) == count, "lost an equal CRC-checked transmission or counted one twice"
    assert [delay for delay, _, _ in rows] == pytest.approx(onsets[:count], abs=0.0002)
    assert all(
        check == "myenergi CRC-16" and item["frame_hex"] == frame.hex() for _, check, item in rows
    )


def test_mains_equal_transmissions_keep_harvest_seam_ownership(tmp_path):
    rate, centre = mains.RATE, 868_000_000
    onsets = (1.991, 1.997, 2.009)
    samples, frame = _equal_energy(onsets)
    meta = write_scene(tmp_path, "repeats", samples, centre, rate)
    requests = parse([f"{centre}:200000:packet-mains-energy"])
    work = decode.Work(
        tmp_path / "repeats.sigmf-meta",
        meta,
        requests,
        0,
        False,
        tmp_path,
        True,
        raise_scan_errors=True,
    )
    results, errors, _, _ = decode.scan(work, None)
    assert not errors
    rows = [
        item for result in results.values() for kind, item in result.output if kind == "messages"
    ]
    assert len(rows) == len(onsets), "lost an equal CRC-checked transmission or counted one twice"
    assert [item["sample_offset"] / rate for item in rows] == pytest.approx(onsets, abs=0.0002)
    assert [item["window_first"] == 0 for item in rows] == [True, True, False]
    assert all(item["passed"] and item["decoded"]["frame_hex"] == frame.hex() for item in rows)


@pytest.mark.parametrize("damage", ["crc", "long-budget", "truncated", "unknown-length", "noise"])
def test_mains_only_retains_in_budget_complete_checked_frames(damage):
    iq, _ = _energy(43 if damage == "unknown-length" else 30, bad=damage == "crc")
    context = Context(0, mains.RATE, 100_000) if damage == "long-budget" else None
    if damage == "truncated":
        iq = iq[:-1700]
    elif damage == "noise":
        rng = np.random.default_rng(345)
        iq = (rng.normal(size=iq.size) + 1j * rng.normal(size=iq.size)).astype("c8")
    assert not list(listen_mains.read(iq, mains.RATE, "mains-energy", context=context))


def test_mains_short_length_alone_does_not_name_a_device():
    iq, _ = _energy(30, unrelated=True)
    [(_, _, data)] = list(listen_mains.read(iq, mains.RATE, "mains-energy"))
    assert not ({"parties", "device_type", "frequency_hz"} & data.keys())


@pytest.mark.parametrize("retain", [False, True])
def test_navtex_harvest_owns_minute_crossing_bulletin(tmp_path, monkeypatch, retain):
    if not retain:

        def forbid_text(*args, **kwargs):
            pytest.fail("summary read attempted to translate the bulletin")

        monkeypatch.setattr(listen_navtex, "_text", forbid_text)
    rate, centre = navtex.RATE, 490_000
    wave = _bulletin(True)
    # The checked heading is in minute one; its end is in minute two.
    first = round(58.25 * rate)
    samples = np.zeros(first + len(wave), dtype=np.complex64)
    samples[first:] = wave
    meta = write_scene(tmp_path, "seam", samples, centre, rate)
    req = parse([f"{centre}:1200:packet-navtex"])
    work = decode.Work(
        tmp_path / "seam.sigmf-meta",
        meta,
        req,
        0,
        False,
        tmp_path,
        retain,
        raise_scan_errors=True,
    )
    results, errors, _, _ = decode.scan(work, None)
    assert not errors
    assert sum(row.frames for row in results.values()) == 1
    messages = [item for row in results.values() for kind, item in row.output if kind == "messages"]
    if retain:
        [saved] = messages
        assert saved["passed"] and saved["decoded"]["text"] == "TEST 5-3\n" + "L" * 165
        assert saved["sample_offset"] / rate == pytest.approx(58.25 + 1 / 3 + 1.4, abs=0.015)
        assert saved["window_first"] == 0, "a crossing bulletin belongs to its opening window"
    else:
        assert not messages


def test_mains_harvest_owns_crossing_packet_and_uses_source_budget(tmp_path):
    rate, centre = mains.RATE, 868_000_000
    wave, frame = _energy(30)
    samples = np.zeros(round(2.1 * rate), dtype=np.complex64)
    first = round(1.997 * rate) - 1000
    samples[first : first + len(wave)] = wave
    meta = write_scene(tmp_path, "burst", samples, centre, rate)
    req = parse([f"{centre}:200000:packet-mains-energy"])
    path = tmp_path / "burst.sigmf-meta"
    work = decode.Work(path, meta, req, 0, False, tmp_path, True, raise_scan_errors=True)
    results, errors, _, _ = decode.scan(work, None)
    assert not errors
    [item] = [item for row in results.values() for kind, item in row.output if kind == "messages"]
    assert item["sample_offset"] / rate == pytest.approx(1.997, abs=0.0002)
    assert item["window_first"] == 0 and item["decoded"]["frame_hex"] == frame.hex()
    _, _, cut, _ = list(windows(path, meta, {Tuning(centre, 200_000)}))[-1]
    [checked], _ = events.packets(meta, cut, "packet-mains-energy", True)
    assert checked[1]["passed"]
    out, _ = events.packets(replace(meta, samples=100_000 * rate), cut, "packet-mains-energy", True)
    assert not out, "a short tuned cut does not reset the original recording budget"


@pytest.mark.parametrize("mode", ["navtex", "mains-energy"])
def test_seaenergy_listen_channel_dispatch(tmp_path, mode):
    if mode == "navtex":
        iq, hz, rate = _bulletin(True), 518_000, navtex.RATE
    else:
        iq, _ = _energy(30)
        hz, rate = 868_000_000, mains.RATE
    cut = Cut(
        tmp_path / "invented.sigmf-data",
        datetime(2026, 1, 1, tzinfo=UTC),
        rate,
        hz,
        rate,
        "cf32_le",
        1.0,
        0,
        len(iq),
        (),
        source_samples=len(iq),
    )
    work = tmp_path / "work"
    work.mkdir(mode=0o700)
    tuned = resample_poly(iq, 4, 1) if mode == "navtex" else iq
    batch = listen.decode_channel(cut, hz, tuned, mode, channel_rate=rate, work=work)
    [item] = batch.messages
    assert item["passed"] and item["mode"] == mode and not batch.calls
    if mode == "navtex":
        assert item["decoded"]["text"].startswith("TEST 5-3\n")
    else:
        assert item["decoded"]["frequency_hz"] == 49.97
        for samples in (None, 100_000 * rate):
            long = replace(cut, source_samples=samples)
            assert not listen.decode_channel(
                long, hz, iq, mode, channel_rate=rate, work=work
            ).messages


@pytest.mark.parametrize("damaged", [False, True])
def test_dvbt2_harvest_keeps_no_programmes_or_iq(tmp_path, damaged):
    rate, centre = 10_000_000, 600_000_000
    iq = resample_poly(t2_signal("crc" if damaged else "", post=1), 35, 32)
    meta = write_scene(tmp_path, "multiplex", iq, centre, rate)
    req = parse([f"{centre}:8000000:observe", f"{centre}:8000000:dvbt2-l1"])
    work = decode.Work(
        tmp_path / "multiplex.sigmf-meta",
        meta,
        req,
        0,
        True,
        tmp_path,
        True,
        cache_types=("dvb-t2", "unknown", "observe"),
        cache_limit=10_000_000,
        raise_scan_errors=True,
    )
    results, errors, _, _ = decode.scan(work, None)
    assert not errors
    rows = {request.decoder: row for (request, _), row in results.items()}
    # Metadata-only belongs to the signalling observation; the independent
    # observer keeps its own cut and cached samples.
    assert rows["dvbt2-l1"].cuts == []
    assert len(rows["observe"].cuts) == 1
    [(kind, item)] = rows["dvbt2-l1"].output
    assert kind == "observations" and item["metadata_only"] is True
    assert len(list(tmp_path.glob("intervals/*.sigmf-data.zst"))) == 1
    assert item["decoder"] == "dvbt2-l1" and "raw" not in item and "text" not in item
    assert all(
        "raw" not in event and "text" not in event
        for row in results.values()
        for _, event in row.output
    )
    facts = item["facts"]
    if damaged:
        assert item["mode"] == "unknown" and facts == {"blocks": 0}
        assert listen_search._broadcast_check("dvb-t2", item) is None
    else:
        assert item["mode"] == "dvb-t2" and item["classification"] == "checked"
        assert (facts["cell_id"], facts["network_id"], facts["t2_system_id"]) == (
            0x1234,
            0x2345,
            0x3456,
        )
        assert facts["plps"][0]["plp_id"] == 41
        assert listen_search._broadcast_check("dvb-t2", item) == "DVB-T2 L1-pre CRC, BCH and LDPC"
