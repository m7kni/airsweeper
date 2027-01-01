"""Explicit packet reader entry points, exercised only on invented IQ."""

import binascii

import numpy as np
import pytest

from airsweeper import listen_mains, listen_navtex
from airsweeper.detectors.base import Context
from airsweeper.harvest.stream import Tuning, windows
from airsweeper.synth import mains, navtex
from airsweeper.synth.base import fm
from airsweeper.synth.scene import write_scene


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
