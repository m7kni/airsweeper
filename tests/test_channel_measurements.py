"""The channel gates and spectra must keep the same decision at the last bit."""

import numpy as np
import pytest
from scipy import signal

from airsweeper.channel import Channel, percentile
from airsweeper.model import Candidate, Span
from airsweeper.synth.scene import mix


@pytest.mark.parametrize("dtype", [np.float32, np.float64])
def test_percentiles_keep_the_sample_order_and_exact_threshold(dtype) -> None:
    rng = np.random.default_rng(746)
    for count in (1, 2, 6, 11, 37, 201, 65539):
        power = rng.random(2 * count, dtype=dtype)[::2]
        power[::7] = 0
        before = power.copy()
        for q in (5, 10, 15, 25, 90, 98, 99):
            expected = np.percentile(before, q)
            actual = percentile(power, q)
            assert actual.dtype == expected.dtype
            assert actual == expected
        np.testing.assert_array_equal(power, before)
        power[-1] = np.nan
        assert np.isnan(percentile(power, 10))


@pytest.mark.parametrize(
    ("count", "envelope_size", "transition_size"),
    [(255, 255, 253), (2048, 512, 256), (2050, 512, 512), (700013, 65536, 65536)],
)
def test_both_channel_spectra_match_welch(
    count: int, envelope_size: int, transition_size: int
) -> None:
    # The two traces can select different segment lengths near a power of
    # two. Include an odd length and a final partial hop after several batches.
    rate = 500_000
    iq = mix([], 0, rate, count / rate, np.random.default_rng(314), tilt_db=0)
    iq[count // 4 : count // 2] *= 30
    times = (Span(0, count / rate),)
    candidate = Candidate(0, -50000, 50000, 0, 20, -30, 1, times)
    channel = Channel(candidate, rate, iq, times, 0.0001)
    active = channel.active
    changes = abs(np.diff(channel.phase_step_hz))
    envelope = np.where(active, abs(iq) ** 2, 0)
    transition = np.where(active[2:] & active[:-2], np.minimum(changes, 4 * np.median(changes)), 0)
    for kind, trace, size in (
        ("envelope", envelope, envelope_size),
        ("transition", transition, transition_size),
    ):
        freqs, expected = signal.welch(trace, rate, nperseg=size)
        power, step = channel._spectrum(kind)
        assert step == freqs[1]
        np.testing.assert_array_equal(power, expected + 1e-30, strict=True)
