"""Squelch and rendered duration on invented non-speech tones."""

import wave

import numpy as np
import pytest

from airsweeper.listen.analogue import intervals, render
from airsweeper.synth.base import fm, unit
from airsweeper.synth.scene import mix

RATE = 48_000


def _tones(seconds, mode):
    t = np.arange(round(seconds * RATE)) / RATE
    chord = sum(np.sin(2 * np.pi * hz * t) for hz in (450, 820, 1250, 1850, 2350))
    # Vary deviation without dropping the carrier, including across a second boundary.
    audio = (350 - 300 * np.cos(4 * np.pi * t)) * chord
    if mode == "airband-am":
        return unit((1 + audio / 4000).astype(np.complex64))
    return fm(audio, RATE)


def _noise(seconds, rms, seed):
    return mix([], 0, RATE, seconds, np.random.default_rng(seed), noise_rms=rms)


def _audio_seconds(folder, iq, mode):
    spans = list(intervals(iq, mode))
    durations = []
    for span in spans:
        calls, _ = render(folder, span, iq)
        for call in calls:
            with wave.open(str(call.wav)) as stream:
                durations.append(stream.getnframes() / stream.getframerate())
    return len(spans), durations


@pytest.mark.parametrize("seed", [4, 7, 10])
@pytest.mark.parametrize(
    ("mode", "seconds", "rms"),
    [("nfm", 2, 0.65), ("nfm", 2, 0.05), ("short-fm", 0.3, 0.05), ("airband-am", 2, 0.05)],
)
def test_whole_carrier(tmp_path, mode, seconds, rms, seed):
    iq = _tones(seconds, mode) + _noise(seconds, rms, seed)
    count, audio = _audio_seconds(tmp_path, iq, mode)
    assert count == 1, audio
    assert audio == pytest.approx([seconds], abs=0.001)


def test_carrier_pause(tmp_path):
    tone = _tones(2, "nfm")
    quiet = _noise(0.5, 0.05, 1)
    iq = np.concatenate((tone, quiet, tone))
    count, audio = _audio_seconds(tmp_path, iq, "nfm")
    assert count == 2
    assert audio == pytest.approx([2.08, 2.08], abs=0.02)


def test_quiet_and_sustained_hiss(tmp_path):
    t = np.arange(4 * RATE) / RATE
    hiss = fm(1900 * np.sin(2 * np.pi * 4800 * t), RATE)
    # One brief clean patch must not open the entire limited noise carrier.
    hiss[RATE : RATE + RATE // 25] = _tones(0.04, "nfm")
    for iq in (_noise(4, 0.1, 1), hiss):
        assert _audio_seconds(tmp_path, iq, "nfm") == (0, [])


@pytest.mark.parametrize("offset", [-3750, 3750])
def test_nearby_carrier_does_not_hide_quiet_modulation(tmp_path, offset):
    t = np.arange(4 * RATE) / RATE
    chord = sum(np.sin(2 * np.pi * hz * t) for hz in (450, 820, 1250, 1850))
    wanted = fm(150 * (1 - 0.9 * np.cos(4 * np.pi * t)) * chord, RATE)
    wanted += _noise(4, 0.35, 7)
    beside = (0.3 * np.exp(2j * np.pi * offset * t)).astype(np.complex64)
    for iq in (wanted, wanted + beside):
        count, audio = _audio_seconds(tmp_path, iq, "nfm")
        assert count == 1
        assert audio == pytest.approx([4.0], abs=0.001)


def test_nearby_carrier_does_not_open_squelch_on_hiss_or_data(tmp_path):
    t = np.arange(2 * RATE) / RATE
    beside = (0.25 * np.exp(2j * np.pi * 4200 * t)).astype(np.complex64)
    rng = np.random.default_rng(3)
    symbols = rng.choice([-1, 1], size=t.size // 40)
    for audio in (1900 * np.sin(2 * np.pi * 4800 * t), 500 * np.repeat(symbols, 40)):
        iq = fm(audio, RATE) + beside
        assert _audio_seconds(tmp_path, iq, "nfm") == (0, [])
