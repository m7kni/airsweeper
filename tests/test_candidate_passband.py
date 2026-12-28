"""Weak sidebands outside the measured candidate, with synthetic IQ only."""

from pathlib import Path

import numpy as np
import pytest

from airsweeper.channel import Channeliser
from airsweeper.detectors.base import Context
from airsweeper.detectors.broadcast import BroadcastFm
from airsweeper.detectors.radar import RadioMicrophone
from airsweeper.examine import Examiner
from airsweeper.model import Candidate, Certainty, Span
from airsweeper.sigmf import Reader
from airsweeper.survey import make_survey
from airsweeper.synth.base import fm
from airsweeper.synth.broadcast import _rds
from airsweeper.synth.sample_clock import clock_line
from airsweeper.synth.scene import mix, write_scene


@pytest.mark.parametrize("rate", [8_000_000, 10_000_000])
@pytest.mark.parametrize("depth", [0.02, 0.0])
def test_wide_clock(tmp_path: Path, rate: int, depth: float) -> None:
    centre, seconds = 320_000_000, 2
    offset = rate // 10
    iq = mix([], centre, rate, seconds, np.random.default_rng(42))
    iq += clock_line(rate, seconds, offset, depth=depth)
    meta = write_scene(tmp_path, "clock", iq, centre, rate)
    with Reader(tmp_path, meta) as reader:
        result = Examiner(reader).run()
    assert not result.errors
    (line,) = [
        o for o in result.observations if abs(o.candidate.centre_hz - centre - offset) < 1000
    ]
    expected = ("sample-clock-line", Certainty.LIKELY) if depth else ("carrier", Certainty.MEASURED)
    assert (line.named.type, line.named.certainty) == expected


def _sideband(iq: np.ndarray, rate_hz: int, hz: float) -> float:
    freqs = np.fft.fftfreq(iq.size, 1 / rate_hz)
    band = np.abs(freqs - hz) < 2400
    return float(np.linalg.norm(np.fft.fft(iq)[band]) / iq.size)


@pytest.mark.parametrize(
    ("rate", "hz", "width", "neighbour"),
    [
        (8_000_000, 320_000_000, 1000, 4000),
        (480_000, 320_000_000, 35_000, 32_768),
        (480_000, 320_000_000, 65_000, 57_000),
    ],
)
def test_unrelated_channel_rejects_neighbour(
    tmp_path: Path, rate: int, hz: int, width: int, neighbour: int
) -> None:
    seconds = 1.1
    centre = hz - rate // 8
    iq = mix([], centre, rate, seconds, np.random.default_rng(13), noise_rms=0.001)
    for shift in (0, neighbour):
        iq += clock_line(rate, seconds, hz - centre + shift, depth=0)
    meta = write_scene(tmp_path, "neighbour", iq, centre, rate)
    c = Candidate(0, hz - width // 2, hz + width // 2, hz, 30, -6, 1, (Span(0, seconds),))
    with Reader(tmp_path, meta) as reader:
        (channel,) = Channeliser(reader, make_survey(reader, burst_map=False)).run([c])
    assert _sideband(channel.iq, channel.rate_hz, neighbour) < 0.01 * _sideband(
        iq, rate, hz - centre + neighbour
    )


@pytest.mark.parametrize("error", [0, 3000])
@pytest.mark.parametrize("kind", ["rds", "radio-mic"])
def test_quiet_fm(tmp_path: Path, kind: str, error: int) -> None:
    # No programme, just pilots and checked synthetic data. Tune the candidate
    # a little high in the second cut to exercise both sides of the filter.
    rate, seconds, offset = 480_000, 0.5, -90_000
    t = np.arange(round(rate * seconds)) / rate
    if kind == "rds":
        hz, width = 99_000_000, 65_000
        deviation = 6750 * np.sin(2 * np.pi * 19_000 * t)
        deviation += 3000 * _rds(seconds)[: t.size] * np.cos(2 * np.pi * 57_000 * t)
        detector = BroadcastFm()
    else:
        hz, width = 610_000_000, 35_000
        deviation = 2500 * np.sin(2 * np.pi * 32_768 * t)
        detector = RadioMicrophone()
    centre, tuned = hz - offset, hz + error
    iq = mix([], centre, rate, seconds, np.random.default_rng(23))
    iq += 0.5 * fm(offset + deviation, rate)
    meta = write_scene(tmp_path, "pilot", iq, centre, rate)
    c = Candidate(0, tuned - width // 2, tuned + width // 2, tuned, 30, -6, 1, (Span(0, seconds),))
    assert detector.wants(c)
    with Reader(tmp_path, meta) as reader:
        (channel,) = Channeliser(reader, make_survey(reader, burst_map=False)).run([c])
    # RDS can still decode via mixing products nearer the carrier. Check that
    # the actual first sideband survives, not just those weaker copies.
    if kind == "rds":
        for side in (-57_000, 57_000):
            residual = hz - channel.centre_hz
            before = _sideband(iq, rate, offset + side)
            assert _sideband(channel.iq, channel.rate_hz, residual + side) > 0.9 * before
    found = {e.type: e for e in detector.examine(channel, Context(centre, rate, seconds))}
    assert kind in found
    if kind == "rds":
        assert found[kind].certainty == Certainty.DECODED
        assert int(found[kind].facts["rds_blocks"]) >= 5
    else:
        assert found[kind].facts["pilot"] == 32.768
