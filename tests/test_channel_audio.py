"""FM and AM audio can be requested independently by detectors on a channel."""

import numpy as np
import pytest
from scipy import signal

from airsweeper.channel import Channel, _line_power
from airsweeper.model import Candidate, Span
from airsweeper.synth.scene import mix


@pytest.mark.parametrize(("size", "samples"), [(255, 255), (512, 2113), (32768, 225000)])
def test_line_spectrum_matches_welch(size, samples):
    # A short odd cut, an incomplete last frame and a cut spanning several batches.
    rate = 50_000
    iq = mix([], 0, rate, samples / rate, np.random.default_rng(3))
    for values in (np.abs(iq) ** 2, np.angle(iq)):
        frequencies, expected = signal.welch(values, rate, nperseg=size)
        power, step = _line_power(values, rate, size)
        assert step == frequencies[1]
        np.testing.assert_array_equal(power, expected)


def test_audio_requests_keep_their_own_samples() -> None:
    times = (Span(0.0, 0.1),)
    candidate = Candidate(0, -5000, 5000, 0, 0.0, 0.0, 1.0, times)

    def channel(seed: int) -> Channel:
        iq = mix([], 0, 25_000, times[0].seconds, np.random.default_rng(seed))
        return Channel(candidate, 25_000, iq, times, noise_power=0.0001)

    first, other = channel(1), channel(2)
    for demodulate in (Channel.audio_fm, Channel.audio_am):
        audio = demodulate(first, 8000)
        expected = audio.copy()
        audio.fill(0)
        np.testing.assert_array_equal(demodulate(first, 8000), expected)
        assert not np.array_equal(demodulate(other, 8000), expected)
        assert demodulate(first, 12_000).size == 1200
        np.testing.assert_array_equal(demodulate(first, 8000), expected)
