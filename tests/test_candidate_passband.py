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
from airsweeper.synth import generators
from airsweeper.synth.base import fm
from airsweeper.synth.broadcast import _rds
from airsweeper.synth.sample_clock import clock_line
from airsweeper.synth.scene import Placement, mix, write_scene
from airsweeper.trial import analyse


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


def test_programme_rds(tmp_path: Path) -> None:
    # Count checked decodes across invented programmes and noise, rather than
    # pinning a result for any one recording. Allow six misses at 15 dB.
    hz, seconds = 99_000_000, 0.65
    station = Placement(generators()["rds"], hz, 15)
    decoded = 0
    for rate, offset in ((250_000, 0), (480_000, 50_000), (960_000, 50_000), (2_400_000, 50_000)):
        centre = hz - offset
        for seed in range(10):
            iq = mix(
                [station],
                centre,
                rate,
                seconds,
                np.random.default_rng(seed),
                noise_rms=0.035,
                tilt_db=0,
            )
            meta = write_scene(tmp_path, "programme", iq, centre, rate)
            with Reader(tmp_path, meta) as reader:
                result = Examiner(reader, only=("broadcast-fm",), serial=True).run()
            assert not result.errors
            decoded += any(
                abs(row.candidate.centre_hz - hz) < 15_000
                and (row.named.type, row.named.certainty) == ("rds", Certainty.DECODED)
                for row in result.observations
            )
    assert decoded >= 34, f"Programme RDS decode rate below 85%: {decoded}/40"


def test_weak_stereo_fm() -> None:
    # Programme and stereo pilot without RDS. Extra noise must not make the
    # discriminator mistake the weak station for a wide digital signal.
    hz, seconds, rate = 98_200_000, 0.8, 960_000
    station = Placement(generators()["wfm"], hz, 10)
    detected = 0
    for seed, offset in ((17, 85_000), (29, 85_000), (31, -85_000), (37, -85_000)):
        rows = analyse([station], hz + offset, seconds, seed, rate, detectors=("broadcast-fm",))
        detected += any(
            abs(row.candidate.centre_hz - hz) < 15_000
            and (row.named.type, row.named.certainty) == ("wfm", Certainty.MEASURED)
            for row in rows
        )
    assert detected >= 3, f"Weak stereo FM disappeared: {detected}/4 detected"


@pytest.mark.parametrize("separation", [-200_000, 200_000])
def test_broadcast_fm_rejects_adjacent_programme(tmp_path: Path, separation: int) -> None:
    hz, seconds, rate = 99_000_000, 0.65, 960_000
    centre, neighbour = hz + 96_000, hz + separation
    # Only the adjacent station is on air. At 45 dB it is 30 dB stronger
    # than the 15 dB wanted programme in the recovery test.
    station = Placement(generators()["rds"], neighbour, 45)
    iq = mix(
        [station], centre, rate, seconds, np.random.default_rng(23), noise_rms=0.002, tilt_db=0
    )
    meta = write_scene(tmp_path, "adjacent", iq, centre, rate)
    cuts = [
        Candidate(i, f - 70_000, f + 70_000, f, 45, -6, 1, (Span(0, seconds),))
        for i, f in enumerate((hz, neighbour))
    ]
    with Reader(tmp_path, meta) as reader:
        wanted, adjacent = Channeliser(reader, make_survey(reader, burst_map=False)).run(cuts)
    context = Context(centre, rate, seconds)
    detector = BroadcastFm()
    assert any(e.type == "rds" for e in detector.examine(adjacent, context))
    assert not list(detector.examine(wanted, context))
    assert np.mean(np.abs(wanted.iq) ** 2) < 0.001 * np.mean(np.abs(adjacent.iq) ** 2)


@pytest.mark.parametrize("error", [0, 3000])
@pytest.mark.parametrize(
    ("kind", "offset"),
    [("rds", -90_000), ("rds", -140_000), ("rds", 140_000), ("radio-mic", -90_000)],
)
def test_quiet_fm(tmp_path: Path, kind: str, offset: int, error: int) -> None:
    # No programme, just pilots and checked synthetic data. Tune the candidate
    # a little high in the second cut to exercise both sides of the filter.
    rate, seconds = 480_000, 0.5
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
    wrapped = None
    if abs(offset) == 140_000:
        # The wider FM cut could fold a tone from the other end of the
        # recording into the tapered part of the passband.
        sign = -1 if offset < 0 else 1
        wrapped = offset + sign * 112_000
        opposite = wrapped - sign * rate
        iq += 0.25 * clock_line(rate, seconds, opposite, depth=0)
    meta = write_scene(tmp_path, "pilot", iq, centre, rate)
    c = Candidate(0, tuned - width // 2, tuned + width // 2, tuned, 30, -6, 1, (Span(0, seconds),))
    assert detector.wants(c)
    with Reader(tmp_path, meta) as reader:
        (channel,) = Channeliser(reader, make_survey(reader, burst_map=False)).run([c])
    # RDS can still decode via mixing products nearer the carrier. Check that
    # the actual first sideband survives, not just those weaker copies.
    if kind == "rds":
        residual = hz - channel.centre_hz
        for side in (-57_000, 57_000):
            before = _sideband(iq, rate, offset + side)
            assert _sideband(channel.iq, channel.rate_hz, residual + side) > 0.9 * before
        if wrapped is not None:
            assert _sideband(channel.iq, channel.rate_hz, wrapped - offset + residual) < (
                0.01 * _sideband(iq, rate, opposite)
            )
    found = {e.type: e for e in detector.examine(channel, Context(centre, rate, seconds))}
    assert kind in found
    if kind == "rds":
        assert found[kind].certainty == Certainty.DECODED
        assert int(found[kind].facts["rds_blocks"]) >= 5
    else:
        assert found[kind].facts["pilot"] == 32.768
