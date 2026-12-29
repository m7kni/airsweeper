"""Opt-in modulation hints from synthetic channels, including the benchmark's negative gate."""

from pathlib import Path

import numpy as np
import pytest

from airsweeper import bench
from airsweeper.channel import Channel
from airsweeper.detectors import detectors
from airsweeper.detectors.base import ChannelDetector, Context
from airsweeper.examine import Examiner
from airsweeper.model import Candidate, Certainty, Evidence, Span
from airsweeper.modulation_advisor import ModulationAdvisor
from airsweeper.sigmf import Reader
from airsweeper.synth import generators
from airsweeper.synth.base import IQ, Generator, gfsk, random_bits
from airsweeper.synth.scene import Placement, mix, resample, write_scene

RATE = 48_000
SECONDS = 8192 / RATE
CENTRE = 100_000_000


def _ook(rng: np.random.Generator, seconds: float) -> IQ:
    return np.repeat(random_bits(rng, round(seconds * RATE / 32)), 32).astype(np.complex64)


def _fsk(rng: np.random.Generator, seconds: float) -> IQ:
    return gfsk(random_bits(rng, round(seconds * RATE / 16)), 16, RATE, 3600, 0.5)


SHAPES = {
    name: Generator(name, RATE, 12_000, (CENTRE, CENTRE), fn)
    for name, fn in (("ook-device", _ook), ("fsk-device", _fsk))
}


def _example(label: str, seed: int) -> IQ:
    target = Placement(SHAPES[label], CENTRE + (seed % 9 - 4) * 530, 14 + seed % 12)
    return mix([target], CENTRE, RATE, SECONDS, np.random.default_rng(seed))


@pytest.fixture(scope="module")
def advisor() -> ChannelDetector:
    def examples(start: int) -> dict[str, list[IQ]]:
        return {label: [_example(label, i) for i in range(start, start + 48)] for label in SHAPES}

    return ModulationAdvisor(examples(0), examples(100), minimum_z=-2.5)


def _ask(detector: ChannelDetector, iq: IQ, pieces: int = 1, rate: int = RATE) -> list[Evidence]:
    seconds = iq.size / rate
    spans = (Span(0, seconds),)
    candidate = Candidate(1, CENTRE - 6000, CENTRE + 6000, CENTRE, 20, 22, 1, spans)
    times = tuple(Span(i, i + seconds / pieces) for i in range(pieces))
    channel = Channel(candidate, rate, iq, times, 0.0001)
    return list(detector.examine(channel, Context(CENTRE, rate, seconds)))


def test_opt_in_and_abstention(advisor: ChannelDetector) -> None:
    assert all(d.name != advisor.name for d in detectors())
    for label in SHAPES:
        cuts = [_example(label, seed) for seed in range(200, 240)]
        hints = [hint for cut in cuts for hint in _ask(advisor, cut)]
        assert len(hints) >= 30
        assert all(hint == Evidence(label, Certainty.LIKELY) for hint in hints)
        assert not _ask(advisor, cuts[0], pieces=2)
        assert not _ask(advisor, cuts[0][:-1])
        assert not _ask(advisor, cuts[0] * 0)
        assert not _ask(advisor, cuts[0] * np.nan)
    with pytest.raises(ValueError, match="expected OOK"):
        ModulationAdvisor({}, {}, minimum_z=-1)


def test_only_explicit_examination_gives_hints(tmp_path: Path, advisor: ChannelDetector) -> None:
    rate = RATE * 2
    iq = resample(_example("fsk-device", 250), RATE, rate)
    meta = write_scene(tmp_path, "invented", iq, CENTRE, rate)
    with Reader(tmp_path, meta) as reader:
        examiner = Examiner(reader)
        assert advisor not in examiner.detectors
        spans = (Span(0, SECONDS),)
        candidate = Candidate(1, CENTRE - 6000, CENTRE + 6000, CENTRE, 20, 22, 1, spans)
        channel = Channel(candidate, rate, reader.read(0, iq.size), spans, 0.0001)
        (finding,) = examiner.ask(advisor, channel)
        assert finding.evidence == Evidence("fsk-device", Certainty.LIKELY)
        assert not examiner.errors


@pytest.mark.parametrize("start", [0, 5])
def test_hint_uses_airtime_within_retained_piece(advisor: ChannelDetector, start: int) -> None:
    iq = np.zeros(2 * RATE, dtype=np.complex64)
    iq[RATE : RATE + 8192] = _example("fsk-device", 250)
    spans = (Span(start + 1, start + 1.5),)
    candidate = Candidate(1, CENTRE - 6000, CENTRE + 6000, CENTRE, 20, 22, 1, spans)
    times = (Span(start, start + 2),)
    channel = Channel(candidate, RATE, iq, times, 0.0001)
    hints = list(advisor.examine(channel, Context(CENTRE, RATE, start + 2)))
    assert hints == [Evidence("fsk-device", Certainty.LIKELY)]


def test_detector_meets_negative_gate(advisor: ChannelDetector) -> None:
    results = []
    for seed in range(300, 320):
        for name in ("noise", "carrier", "pulses", "comb-pulsed", "comb-steady"):
            placements = []
            if name != "noise":
                signal = generators()[name]
                placements.append(Placement(signal, CENTRE + (seed - 310) * 450, 25))
            iq = mix(placements, CENTRE, RATE, SECONDS, np.random.default_rng(seed))
            hints = _ask(advisor, iq)
            assert all(h.certainty == Certainty.LIKELY for h in hints)
            results.append(
                bench.Result(
                    bench.Task("negative", name, 0, seed),
                    others=tuple((h.type, int(h.certainty)) for h in hints),
                    candidates=1,
                )
            )
    assert not bench.judge(bench.summarise(results))
