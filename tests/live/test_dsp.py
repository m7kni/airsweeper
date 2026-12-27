from __future__ import annotations

import numpy as np
import pytest

from airsweeper.live import dsp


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
