from __future__ import annotations

import numpy as np
import pytest

from airsweeper.live import dsp
from airsweeper.synth.base import fm
from airsweeper.synth.scene import mix


def _carrier(count: int, rate: int) -> dsp.IQ:
    return np.complex64(0.25) * fm(np.full(count, -rate * 3 / 32), rate)


def _assert_burst(db: list[int], start: int) -> None:
    carrier = len(db) * 13 // 32  # the tone is 3/32 of the sampled band below centre
    assert db[carrier] >= -18, f"burst missing at the carrier bin (sample {start})"
    assert np.argmax(db) == carrier


@pytest.mark.parametrize("rate", [2_400_000, 10_000_000])
def test_short_burst_is_visible(rate: int) -> None:
    iq = np.zeros(rate // 5, dtype=np.complex64)
    burst = _carrier(rate // 200, rate)
    # Sweep a single burst across the interval. Include exact edges and an off-grid start.
    for start in (0, 1, *range(len(burst), len(iq), len(burst))):
        stop = start + len(burst)
        iq[start:stop] = burst
        _assert_burst(dsp.spectrum(iq), start)
        iq[start:stop] = 0


def test_tail_burst_is_visible() -> None:
    # A burst wholly in the last partial FFT block must not disappear either.
    start = 8192
    burst = _carrier(1024, 2_400_000)
    iq = np.zeros(start + len(burst), dtype=np.complex64)
    iq[start:] = burst
    _assert_burst(dsp.spectrum(iq), start)


def test_mean_spectrum_counts_quiet_time() -> None:
    rate = 2_400_000
    iq = np.zeros(rate // 5, dtype=np.complex64)
    burst = _carrier(rate // 200, rate)
    iq[-len(burst) :] = burst
    peak, mean = dsp.spectrum_levels(iq)
    carrier = len(peak) * 13 // 32
    assert -13 <= peak[carrier] <= -11  # 0.25 of full-scale amplitude is about -12 dBFS
    assert -30 <= mean[carrier] <= -26  # a 1/40 duty cycle reduces mean power by about 16 dB


@pytest.mark.parametrize("rate", [250_000, 2_400_000, 10_000_000])
@pytest.mark.parametrize("mode", ["am", "nfm", "usb", "lsb"])
def test_a_tone_comes_back_in_any_blocks(mode: str, rate: int) -> None:
    offset, tone = 30_000, 1000
    at = np.arange(round(0.6 * rate)) / rate
    wave = 2 * np.pi * tone * at
    inside = {
        "am": 1 + 0.5 * np.sin(wave),
        "nfm": np.exp(2j * np.sin(wave)),
        "usb": np.exp(1j * wave),
        "lsb": np.exp(-1j * wave),
    }[mode]
    # a second station 25 kHz away, with another tone, which must stay out
    other = np.exp(2j * np.pi * (offset + 25_000) * at) * (1 + 0.5 * np.sin(2 * np.pi * 2300 * at))
    iq = (0.1 * (inside * np.exp(2j * np.pi * offset * at) + other)).astype(np.complex64)

    def heard(cuts: list[int]) -> np.ndarray:
        sound = dsp.Sound(rate, offset, mode)
        out = b"".join(sound.feed(piece) for piece in np.split(iq, cuts))
        assert abs(len(out) / 2 / sound.rate_hz - 0.6) < 0.01
        return np.frombuffer(out, "<i2").astype(float)

    sound = heard([len(iq) // 3, len(iq) // 3 + 7, len(iq) // 2])[4000:]
    power = np.abs(np.fft.rfft(sound * np.hanning(len(sound)))) ** 2
    hz = np.fft.rfftfreq(len(sound), 1 / dsp.Sound(rate, offset, mode).rate_hz)
    near = np.abs(hz - tone) < 15
    assert power[near].sum() > 0.97 * power.sum()


def test_the_other_sideband_stays_out() -> None:
    rate = 250_000
    at = np.arange(rate) / rate
    iq = (
        0.1 * np.exp(2j * np.pi * (30_000 - 1000) * at) + 0.1 * np.exp(2j * np.pi * 31_700 * at)
    ).astype(np.complex64)
    out = np.frombuffer(dsp.Sound(rate, 30_000, "usb").feed(iq), "<i2").astype(float)[4000:]
    power = np.abs(np.fft.rfft(out * np.hanning(len(out)))) ** 2
    hz = np.fft.rfftfreq(len(out), 1 / dsp.Sound(rate, 30_000, "usb").rate_hz)
    assert power[np.abs(hz - 1000) < 15].sum() < 1e-3 * power[np.abs(hz - 1700) < 15].sum()


def test_quiet_am_audio_has_bounded_gain() -> None:
    rate = 250_000
    for seed in (0, 1, 2):
        iq = mix([], 0, rate, 1, np.random.default_rng(seed), noise_rms=0.001)
        sound = dsp.Sound(rate, 30_000, "am")
        pcm = np.frombuffer(sound.feed(iq), "<i2").astype(float) / 32_767
        assert np.sqrt(np.mean(pcm[sound.rate_hz // 2 :] ** 2)) < 0.02, (
            "quiet-channel audio was amplified into hiss"
        )
