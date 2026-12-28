"""Structural matches are observations even on a clean channel."""

import numpy as np
import pytest

from airsweeper import listen_pulses
from airsweeper.synth import polled_fsk, pulses, srd


@pytest.mark.parametrize("bits", [24, 36, 0, 128])
def test_observations(bits):
    rng = np.random.default_rng(7)
    if bits == 128:
        mode = "fsk-2504"
        gen = next(g for g in srd.GENERATORS if g.type == mode)
        rate = int(gen.rate_hz)
        x = gen.make(rng, 1.0)
    elif bits:
        mode = "repeated-ppm"
        x, rate = pulses.ppm(rng, bits, 3)
        assert not list(listen_pulses.read(pulses.ppm(rng, bits, 2)[0], rate, mode))
    else:
        mode = "fsk-30000"
        x, rate = pulses.fsk(rng, 25)
        assert not list(listen_pulses.read(pulses.fsk(rng, 28)[0], rate, mode))
    noise = 0.001 * (rng.normal(size=len(x)) + 1j * rng.normal(size=len(x)))
    rows = list(listen_pulses.read(x + noise, rate, mode))
    assert rows
    for t, check, row in rows:
        assert t >= 0 and check is None and row["certainty"] == "measured"
        assert row.get("row_bits", row.get("frame_bits", row.get("length"))) == (bits or 25)
    assert not list(listen_pulses.read(noise, rate, mode))
    assert not list(
        listen_pulses.read(x * np.exp(2j * np.pi * 0.455 * np.arange(len(x))) + noise, rate, mode)
    )


def test_polled_calls_across_reader_windows():
    x = polled_fsk.polls(np.random.default_rng(3), 3.2)
    # The second of these calls straddles the end of the reader's first window.
    calls = list(listen_pulses.read(x, polled_fsk.RATE, "polled-20000"))
    shift = round((1.007 - calls[1][0]) * polled_fsk.RATE)
    moved = np.r_[np.zeros(max(0, shift), "c8"), x[max(0, -shift) :]]
    rows = list(listen_pulses.read(moved, polled_fsk.RATE, "polled-20000"))
    assert len(calls) == len(rows) >= 4
    assert [r[0] - c[0] for r, c in zip(rows, calls, strict=True)] == pytest.approx(
        [shift / polled_fsk.RATE] * len(rows), abs=0.0005
    )
    assert all(r[1] is None and r[2]["frame_bits"] == 114 for r in rows)
    # Without a length of its own, the harvest would take a call to last until the end of its cut.
    assert [r[2].get("duration_s") for r in rows] == pytest.approx([0.013] * len(rows))
    assert [r[2]["blank"] for r in rows][:4] == [True, True, True, False]


def test_pattern_below_another_burst():
    gen = next(g for g in srd.GENERATORS if g.type == "fsk-2504")
    x = gen.make(np.random.default_rng(7), 1.0)
    rate = int(gen.rate_hz)
    mixture = np.concatenate([np.full(rate // 100, 100 + 0j), np.zeros(rate // 100), x])
    rows = list(listen_pulses.read(mixture, rate, "fsk-2504"))
    assert rows
    assert all(t >= 0.02 and check is None for t, check, _ in rows)
