"""Direct and swept readings of the same invented short transmissions."""

from pathlib import Path

import numpy as np
import pytest

from airsweeper.catalogue import Analysis
from airsweeper.detectors.burst_formats import LENGTH_FSK
from airsweeper.examine import Examiner
from airsweeper.model import Certainty
from airsweeper.packet_spec import PacketTrials
from airsweeper.sigmf import Reader
from airsweeper.synth.base import IQ, fm
from airsweeper.synth.burst_formats import framed
from airsweeper.synth.scene import mix, resample, write_scene

RATE = 960_000
CENTRE = 433_500_000


def _scene(seed: int, case: str) -> IQ:
    rng = np.random.default_rng(seed)
    packet = framed(rng, 0.15)
    iq = mix([], CENTRE, RATE, 0.6, rng)
    start = RATE // 20
    length = RATE // 100
    if case in ("overlap", "pulse"):
        iq[start : start + length] *= 2
    if case in ("overlap", "asymmetric", "damaged"):
        if case == "damaged":
            # Invert a section of the payload, preserving sync and duration.
            packet[13_200:13_328] = packet[13_200:13_328].conj()
        if case != "overlap":
            # Attenuate the high tone by 4 dB, without changing its timing.
            packet[np.angle(packet * np.roll(packet, 1).conj()) > 0] *= 0.63
        snr = 18 if case == "overlap" else 14
        wave = resample(packet, 240_000, RATE)
        iq[: wave.size] += wave * (0.01 * np.sqrt(75_000 / RATE * 10 ** (snr / 10)))
    if case in ("single", "apart", "together"):
        tone = fm(np.full(length, 19_000.0), RATE)
        iq[start : start + length] += 0.03 * tone
        if case != "single":
            if case == "apart":
                start += 3 * length
            iq[start : start + length] += 0.02 * tone.conj()
    return iq


def _read(folder: Path, case: str, seed: int) -> Analysis:
    meta = write_scene(folder, case, _scene(seed, case), CENTRE, RATE)
    with Reader(folder, meta) as reader:
        direct = list(LENGTH_FSK.bursts(reader.read(0, meta.samples), RATE))
        assert len(direct) == int(case in ("overlap", "asymmetric", "damaged"))
        result = Examiner(reader, only=["burst-formats"]).run()
    assert not result.errors and not result.not_examined
    return result


@pytest.mark.parametrize("seed", [0, 3])
@pytest.mark.parametrize("case", ["overlap", "asymmetric", "damaged"])
def test_short_packet(tmp_path: Path, case: str, seed: int) -> None:
    # Even a valid check on one packet gives only a measurement.
    result = _read(tmp_path, case, seed)
    named = [o for o in result.observations if o.named.type]
    assert [(o.named.type, o.named.certainty) for o in named] == [
        ("fsk-length-30k", Certainty.MEASURED)
    ]
    assert named[0].examined and abs(named[0].candidate.centre_hz - CENTRE) < 6_000


@pytest.mark.parametrize("case", ["overlap", "asymmetric"])
@pytest.mark.parametrize(
    ("seeds", "expected"),
    [
        ((0, 0, 0), Certainty.MEASURED),
        ((0, 3, 6), Certainty.DECODED),
        ((0, 3, 6, 7, 1), Certainty.DECODED),
    ],
)
def test_whole_recording(
    tmp_path: Path, case: str, seeds: tuple[int, ...], expected: Certainty
) -> None:
    # Space bursts 128 ms apart, keeping their timing relative to the survey rows.
    iq = np.concatenate([_scene(seed, case)[: round(0.128 * RATE)] for seed in seeds])
    meta = write_scene(tmp_path, case, iq, CENTRE, RATE)
    with Reader(tmp_path, meta) as reader:
        trials = PacketTrials()
        packets = list(
            LENGTH_FSK.bursts(reader.read(0, meta.samples), RATE, trials=trials, channel_id=0)
        )
        assert len(packets) == len(seeds)
        assert trials.matches == trials.total == len(set(seeds))
        result = Examiner(reader, only=["burst-formats"]).run()
    assert not result.errors and not result.not_examined
    named = [o for o in result.observations if o.named.type]
    assert [(o.named.type, o.named.certainty) for o in named] == [("fsk-length-30k", expected)]
    assert named[0].examined and not named[0].inside


@pytest.mark.parametrize("case", ["overlap", "pulse"])
def test_dense_pulses(tmp_path: Path, case: str) -> None:
    # Repeat an aligned slice often enough to exceed the per-survey recovery budget.
    iq = np.tile(_scene(0, case)[:65_536], 80)
    meta = write_scene(tmp_path, case, iq, CENTRE, RATE)
    with Reader(tmp_path, meta) as reader:
        result = Examiner(reader, only=["burst-formats"]).run()
    assert not result.errors and not result.not_examined
    cores = [o for o in result.observations if 50_000 < o.candidate.width_hz < 100_000]
    if case == "overlap":
        (core,) = cores
        assert 0 < len(core.candidate.spans) <= 64
        assert core.examined and core.named.type == "fsk-length-30k"
        assert core.named.certainty == Certainty.MEASURED
    else:
        assert not cores
        assert not any(o.named.type for o in result.observations)


@pytest.mark.parametrize("case", ["single", "apart", "together", "pulse", "noise"])
def test_no_packet(tmp_path: Path, case: str) -> None:
    result = _read(tmp_path, case, 0)
    assert not any(o.named.type for o in result.observations)
    if case in ("apart", "together"):
        assert not any(
            o.candidate.low_hz <= CENTRE - 19_000 and o.candidate.high_hz >= CENTRE + 19_000
            for o in result.observations
        )
