"""Invented mains energy device links through the normal readers."""

import binascii
from dataclasses import replace

import numpy as np
import pytest
from scipy.signal import resample_poly

from airsweeper.channel import Channel
from airsweeper.detectors.base import Context
from airsweeper.detectors.fast_pair import FastPair
from airsweeper.detectors.mains import MainsEnergy
from airsweeper.harvest import decode, parse
from airsweeper.harvest.stream import Tuning, windows
from airsweeper.model import Candidate, Certainty, Span
from airsweeper.synth import mains
from airsweeper.synth.base import fm
from airsweeper.synth.scene import write_scene
from tests.harness import assert_named, evidence


def _channel(iq, rate=mains.RATE):
    spans = (Span(0, len(iq) / rate),)
    candidate = Candidate(0, -80000, 80000, 0, 20, -30, 1, spans)
    return Channel(candidate, rate, iq, spans, 0.0001)


def _read(wave, seconds=3600):
    subject = _channel(np.pad(wave, 1000))
    return list(MainsEnergy().examine(subject, Context(0, 2400000, seconds)))


def test_sweep():
    observed = assert_named(
        "mains-energy", Certainty.DECODED, detectors=["mains-energy", "fast-pair"]
    )
    hit = evidence(observed, "mains-energy")
    assert hit and not hit.content and hit.facts["frame_type"] in {"short", "medium", "long"}


@pytest.mark.parametrize(
    ("length", "expected"),
    [
        (30, {"frame_type": "short", "voltage_v": 230.1}),
        (34, {"frame_type": "medium"}),
        (38, {"frame_type": "length-38"}),
        (56, {"frame_type": "length-56"}),
        (
            61,
            {
                "frame_type": "long",
                "voltage_1_v": 230.1,
                "voltage_2_v": 229.9,
                "voltage_3_v": 231.0,
                "frequency_hz": 50.02,
            },
        ),
    ],
)
@pytest.mark.parametrize("padding", [0, 3, 21])
def test_checked_fields_only(length, expected, padding):
    (hit,) = _read(mains.burst(np.random.default_rng(42), length, padding=padding))
    assert hit.certainty == Certainty.DECODED
    assert hit.facts == expected and not hit.content


def test_omit_implausible_values_and_withhold_on_excessive_search():
    wave = mains.burst(np.random.default_rng(5), readings=(0, 2410, 60000, 334))
    (hit,) = _read(wave)
    assert hit.facts == {"frame_type": "long", "voltage_2_v": 241.0}
    (hit,) = _read(wave, seconds=10**7)
    assert hit.certainty == Certainty.MEASURED and not hit.facts and not hit.content


@pytest.mark.parametrize("flip", [*range(56), 62, 100, 552, 567])
def test_no_bit_repairs(flip):
    assert not _read(mains.burst(np.random.default_rng(42), flip=flip))


@pytest.mark.parametrize("length", [37, 39, 55, 57])
def test_neighbouring_lengths_rejected_even_with_valid_crc(length):
    assert not _read(mains.burst(np.random.default_rng(7), length))


@pytest.mark.parametrize("length", [38, 56])
def test_new_lengths_require_intact_crc(length):
    # First check bit follows the seven header octets, length and payload.
    assert not _read(mains.burst(np.random.default_rng(7), length, flip=8 * (8 + length)))


def test_unknown_length_incomplete_frame_and_noise():
    rng = np.random.default_rng(11)
    assert not _read(mains.burst(rng, 31))
    wave = mains.burst(rng, padding=0)
    assert not _read(wave[:-100])
    assert not _read(wave[9:])  # A missing leading bit is not implicit.
    assert not _read(wave[:-9])
    assert not _read((rng.normal(size=200000) + 1j * rng.normal(size=200000)).astype("c8"))


@pytest.mark.parametrize("rate", [250000, 500000, 640000])
def test_repeated_weak_bursts_stay_measurable(rate):
    rng = np.random.default_rng(12)
    frame = mains.burst(rng, 61, flip=200)
    samples = resample_poly(np.tile(np.pad(frame, 17000), 6), rate, mains.RATE)
    noise = rng.normal(size=len(samples)) + 1j * rng.normal(size=len(samples))
    iq = (samples + 0.24 * noise).astype("c8")
    channel = _channel(iq, rate)
    context = Context(0, rate, channel.seconds)
    assert not list(MainsEnergy().examine(channel, context))
    (hit,) = FastPair().examine(channel, context)
    assert hit.certainty == Certainty.MEASURED and not hit.content and not hit.facts


def _short(preamble=0xAA):
    # An independent 30-byte fixture. The low voltage octet is payload byte 26.
    data = bytearray(31)
    data[0] = 30
    data[26] = 0xFD ^ 0x65
    data[27] = 0x08 ^ 0x64
    check = binascii.crc_hqx(data, 0x1D0F) ^ 0xFFFF
    packet = bytes([preamble]) * 3 + bytes.fromhex("69817e96") + data + check.to_bytes(2, "big")
    bits = np.unpackbits(np.frombuffer(packet, dtype=np.uint8))
    rate = 640000
    indices = np.arange(int(len(bits) * rate * 417 / 32000000)) * 32000000 // (417 * rate)
    return fm(np.where(bits[indices], 38400.0, -38400.0), rate)


def test_corrected_preamble():
    assert not _read(_short(0x55))
    assert _read(_short())


def test_noisy_offset_frame():
    rng = np.random.default_rng(17)
    x = np.pad(_short(), 1200)
    noise = rng.normal(size=x.size) + 1j * rng.normal(size=x.size)
    shifted = x * np.exp(2j * np.pi * 2000 * np.arange(x.size) / 640000)
    hits = _read((shifted + 0.36 * noise).astype("c8"))
    assert [hit.facts for hit in hits] == [{"frame_type": "short", "voltage_v": 230.1}]


@pytest.mark.parametrize("shift", range(4))
def test_weak_frame_sample_shift(shift):
    # Shift the noise with the signal so only the sampling phase changes.
    rng = np.random.default_rng(6)
    x = np.pad(_short(), 1200)
    noise = rng.normal(size=x.size) + 1j * rng.normal(size=x.size)
    weak = (x + 0.45 * noise).astype("c8")
    hits = _read(np.pad(weak, (shift, 3 - shift)))
    assert [hit.certainty for hit in hits] == [Certainty.DECODED]
    assert hits[0].facts == {"frame_type": "short", "voltage_v": 230.1}


def test_full_recording_budget(tmp_path):
    iq = np.pad(_short(), 128000)
    meta = write_scene(tmp_path, "budget", iq, 868000000, 640000)
    path = tmp_path / "budget.sigmf-meta"
    # Charge the full recording. Five lengths at 40 hypotheses cross 1e-6
    # near 61,538 seconds at 640 kS/s, earlier than with three lengths.
    for seconds, expected in [
        (61000, Certainty.DECODED),
        (62000, Certainty.MEASURED),
        (90000, Certainty.MEASURED),
        (110000, Certainty.MEASURED),
    ]:
        recording = replace(meta, samples=seconds * meta.rate_hz)
        ctx = Context(recording.centre_hz, recording.rate_hz, recording.seconds)
        bank = windows(path, recording, {Tuning(868000000, 200000)}, blocks=iter([iq]))
        hits = [hit for _, _, ch, _ in bank for hit in MainsEnergy().examine(ch, ctx)]
        assert [hit.certainty for hit in hits] == [expected]
        assert bool(hits[0].facts) == (expected == Certainty.DECODED)


@pytest.mark.parametrize(
    ("length", "expected"),
    [
        (30, {"frame_type": "short", "voltage_v": 230.1}),
        (38, {"frame_type": "length-38"}),
        (56, {"frame_type": "length-56"}),
    ],
)
def test_explicit_mains_harvest(tmp_path, length, expected):
    rate = 640000
    wave = _short() if length == 30 else mains.burst(np.random.default_rng(16), length)
    iq = np.pad(wave, rate // 5)
    meta = write_scene(tmp_path, "burst", iq, 868000000, rate)
    requests = parse(["868000000:200000:mains-energy"])
    path = tmp_path / "burst.sigmf-meta"
    work = decode.Work(path, meta, requests, 0, False, tmp_path, True, raise_scan_errors=True)
    rows, errors, _, _ = decode.scan(work, None)
    assert not errors
    assert [
        (item["passed"], item["decoded"])
        for row in rows.values()
        for kind, item in row.output
        if kind == "messages"
    ] == [(True, expected)]
