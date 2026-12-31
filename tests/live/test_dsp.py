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
        peak, _ = next(dsp.Spectrum(len(iq)).feed(iq))
        _assert_burst(peak, start)
        iq[start:stop] = 0


def test_tail_burst_is_visible() -> None:
    # A burst wholly in the last partial FFT block must not disappear either.
    start = 8192
    burst = _carrier(1024, 2_400_000)
    iq = np.zeros(start + len(burst), dtype=np.complex64)
    iq[start:] = burst
    peak, _ = next(dsp.Spectrum(len(iq)).feed(iq))
    _assert_burst(peak, start)


def test_streaming_rows_do_not_join_across_a_gap() -> None:
    size = 100_000
    levels = dsp.Spectrum(size)
    tone = _carrier(size, 2_400_000)
    quiet = np.zeros_like(tone)
    assert not list(levels.feed(tone[:-1]))
    levels.reset()
    rows = list(levels.feed(np.concatenate((quiet, tone, tone[:8193]))))
    assert rows == [next(dsp.Spectrum(size).feed(iq)) for iq in (quiet, tone)]
    tail = tone[:8193]
    assert levels.finish() == next(dsp.Spectrum(len(tail)).feed(tail))
    assert not levels.pending


def test_mean_spectrum_counts_quiet_time() -> None:
    rate = 2_400_000
    iq = np.zeros(rate // 5, dtype=np.complex64)
    burst = _carrier(rate // 200, rate)
    iq[-len(burst) :] = burst
    peak, mean = next(dsp.Spectrum(len(iq)).feed(iq))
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


_AUDIO_RATE = 250_000


def _read_sound(sound: dsp.Sound, *pieces: dsp.IQ) -> np.ndarray:
    pcm = b"".join(sound.feed(piece) for piece in pieces)
    return np.frombuffer(pcm, "<i2").astype(float) / 32_767


def _rms(values: np.ndarray) -> float:
    return float(np.sqrt(np.mean(values**2)))


def test_agc_follows_time_not_feed_boundaries() -> None:
    at = np.arange(_AUDIO_RATE) / _AUDIO_RATE
    carrier = fm(np.full(len(at), 30_000.0), _AUDIO_RATE)
    envelope = np.where(at < 0.4, 0.3, 0.03) * (1 + 0.5 * np.sin(2 * np.pi * 1000 * at))
    iq = (carrier * envelope).astype(np.complex64)
    whole = dsp.Sound(_AUDIO_RATE, 30_000, "am")
    split = dsp.Sound(_AUDIO_RATE, 30_000, "am")
    expected = _read_sound(whole, iq)
    actual = _read_sound(split, *np.split(iq, np.arange(3, len(iq), 2207)))
    np.testing.assert_allclose(actual, expected, atol=1 / 32_767, rtol=0)
    assert 0.07 < _rms(actual[-split.rate_hz // 5 :]) < 0.19


def test_iq_dc_is_removed_before_mixing_a_nearby_fm_signal() -> None:
    at = np.arange(_AUDIO_RATE) / _AUDIO_RATE
    iq = np.complex64(0.2) * fm(750 + 1000 * np.sin(2 * np.pi * 1100 * at), _AUDIO_RATE)
    clean = dsp.Sound(_AUDIO_RATE, 750, "nfm")
    biased = dsp.Sound(_AUDIO_RATE, 750, "nfm")
    steady = slice(clean.rate_hz // 2, None)
    expected = _read_sound(clean, iq)[steady]
    actual = _read_sound(biased, iq + np.complex64(0.65 - 0.25j))[steady]
    assert _rms(expected) > 0.03
    assert _rms(actual - expected) < 0.1 * _rms(expected)


@pytest.mark.parametrize("mode", ["am", "nfm"])
def test_iq_calibration_preserves_a_carrier_at_centre(mode: str) -> None:
    at = np.arange(_AUDIO_RATE) / _AUDIO_RATE
    tone = np.sin(2 * np.pi * 1000 * at)
    iq = (
        (0.15 * (1 + 0.5 * tone)).astype(np.complex64)
        if mode == "am"
        else np.complex64(0.15) * fm(1000 * tone, _AUDIO_RATE)
    )
    offset = np.complex64(-0.23 + 0.29j)
    clean = dsp.Sound(_AUDIO_RATE, 0, mode)
    calibrated = dsp.Sound(_AUDIO_RATE, 0, mode, iq_dc=complex(offset))
    steady = slice(clean.rate_hz // 2, None)
    expected = _read_sound(clean, iq)[steady]
    actual = _read_sound(calibrated, iq + offset)[steady]
    assert _rms(expected) > 0.03
    np.testing.assert_allclose(actual, expected, atol=1 / 32_767, rtol=0)


def test_carrier_squelch_at_centre_ignores_iq_dc() -> None:
    # The same audio tone is first below and then above the gate, despite a large static spur.
    tone = fm(np.full(_AUDIO_RATE // 2, 1000.0), _AUDIO_RATE)
    spur = np.complex64(0.5 + 0.1j)
    quiet = spur + np.complex64(0.02) * tone
    loud = spur + np.complex64(0.2) * tone
    sound = dsp.Sound(_AUDIO_RATE, 0, "usb", carrier_squelch_dbfs=-20)
    tail = slice(-sound.rate_hz // 5, None)
    assert not _read_sound(sound, quiet)[tail].any()
    assert _rms(_read_sound(sound, loud)[tail]) > 0.08
    assert not _read_sound(sound, quiet)[tail].any()


def test_noise_squelch_closes_on_hiss_even_above_carrier_threshold() -> None:
    offset = 30_000
    at = np.arange(_AUDIO_RATE // 2) / _AUDIO_RATE
    station = np.complex64(0.3) * fm(offset + 1000 * np.sin(2 * np.pi * 1000 * at), _AUDIO_RATE)
    carrier_only = dsp.Sound(_AUDIO_RATE, offset, "nfm", carrier_squelch_dbfs=-35)
    both = dsp.Sound(_AUDIO_RATE, offset, "nfm", carrier_squelch_dbfs=-35, noise_squelch_dbfs=-25)
    tail = slice(-both.rate_hz // 5, None)
    for seed in (0, 1, 2):
        noise = mix([], 0, _AUDIO_RATE, 0.5, np.random.default_rng(seed), noise_rms=0.25)
        assert _rms(_read_sound(carrier_only, noise)[tail]) > 0.03
        assert not _read_sound(both, noise)[tail].any()
        assert _rms(_read_sound(both, station)[tail]) > 0.05
        assert not _read_sound(both, np.zeros_like(station))[tail].any()


@pytest.mark.parametrize("ctcss_hz", [100, 250])
def test_optional_ctcss_filter_rejects_sub_voice_tone(ctcss_hz: int) -> None:
    offset = 30_000
    at = np.arange(_AUDIO_RATE) / _AUDIO_RATE
    voice_hz = 1000
    deviation = 500 * np.sin(2 * np.pi * ctcss_hz * at) + 1000 * np.sin(2 * np.pi * voice_hz * at)
    iq = np.complex64(0.25) * fm(offset + deviation, _AUDIO_RATE)
    plain = dsp.Sound(_AUDIO_RATE, offset, "nfm")
    filtered = dsp.Sound(_AUDIO_RATE, offset, "nfm", ctcss_filter=True)
    count = round(0.4 * plain.rate_hz)  # a whole number of cycles of both tones

    def levels(sound: dsp.Sound) -> tuple[float, float]:
        spectrum = np.abs(np.fft.rfft(_read_sound(sound, iq)[-count:]))
        return float(spectrum[ctcss_hz * 2 // 5]), float(spectrum[voice_hz * 2 // 5])

    tone_before, voice_before = levels(plain)
    tone_after, voice_after = levels(filtered)
    assert tone_after < 0.38 * tone_before
    assert 0.97 < voice_after / voice_before < 1.03


def test_nfm_deviation_sets_audio_scale() -> None:
    offset = 30_000
    at = np.arange(_AUDIO_RATE) / _AUDIO_RATE
    iq = np.complex64(0.25) * fm(offset + 1000 * np.sin(2 * np.pi * 1000 * at), _AUDIO_RATE)
    wide = dsp.Sound(_AUDIO_RATE, offset, "nfm", nfm_deviation_hz=5000)
    narrow = dsp.Sound(_AUDIO_RATE, offset, "nfm", nfm_deviation_hz=2500)
    expected, actual = _read_sound(wide, iq), _read_sound(narrow, iq)
    assert _rms(expected) > 0.05
    np.testing.assert_allclose(actual, 2 * expected, atol=1.01 / 32_767, rtol=0)
