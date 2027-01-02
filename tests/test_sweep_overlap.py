"""A strong signal cannot explain a weaker burst while it is off air."""

from functools import partial
from pathlib import Path

import numpy as np
import pytest

from airsweeper.candidates import _splatter
from airsweeper.examine import Examiner
from airsweeper.model import Candidate, Certainty, Evidence, Finding, Span
from airsweeper.sigmf import Reader
from airsweeper.survey import make_survey
from airsweeper.synth import generators
from airsweeper.synth.scene import Placement, mix, write_scene

CENTRE = 220_000_000
BLOCKER = Candidate(
    0, CENTRE - 50_000, CENTRE + 50_000, CENTRE, 35, -20, 0.7, (Span(0, 0.4), Span(0.7, 1))
)


def burst(start: float, offset: int, below_db: int = 20) -> Candidate:
    hz = CENTRE + offset
    return Candidate(
        1,
        hz - 1000,
        hz + 1000,
        hz,
        10,
        -20 - below_db,
        0.005,
        (Span(start, start + 0.005),),
        origin="burst",
    )


@pytest.mark.parametrize(("offset", "below_db"), [(53_000, 5), (80_000, 20), (60_000, 8)])
def test_splatter_needs_overlap(offset: int, below_db: int) -> None:
    # FM edge, distant spill and switch click. Touching an endpoint is not overlap.
    assert _splatter(burst(0.397, offset, below_db), [BLOCKER])
    assert not _splatter(burst(0.4, offset, below_db), [BLOCKER])


@pytest.mark.parametrize("covers", [False, True])
def test_only_simultaneous_pieces_are_inside(tmp_path: Path, covers: bool) -> None:
    iq = mix([], CENTRE, 2_400_000, 0.1, np.random.default_rng(1))
    meta = write_scene(tmp_path, "scene", iq, CENTRE, 2_400_000)
    with Reader(tmp_path, meta) as reader:
        examiner = Examiner(reader, only=[])
        evidence = Evidence("dab", Certainty.MEASURED, covers=(BLOCKER.low_hz, BLOCKER.high_hz))
        findings = {0: [Finding("ofdm", 1, evidence)]}
        inside = examiner._explained if covers else partial(examiner._covered, burst_row_s=0.001)
        assert inside([BLOCKER, burst(0.75, 20_000)], findings) == {1}
        assert inside([BLOCKER, burst(0.5, 20_000)], findings) == set()


@pytest.mark.parametrize("duration", [0.4, 0.7, 1.0])
def test_ofdm_airtime_tracks_the_transmission(tmp_path: Path, duration: float) -> None:
    scene = [Placement(generators()["dab"], CENTRE, 20, seconds=duration)]
    iq = mix(scene, CENTRE, 2_400_000, 1, np.random.default_rng(1))
    meta = write_scene(tmp_path, "scene", iq, CENTRE, 2_400_000)
    with Reader(tmp_path, meta) as reader:
        survey = make_survey(reader)
        # No matching candidate: the slice detector must supply its own times.
        found, _ = Examiner(reader, only=["ofdm"]).slice_step(survey, [])
    (signal,) = found
    stop = min(duration, survey.seconds)
    assert signal.duty == pytest.approx(stop / survey.seconds, abs=0.04)
    assert signal.spans[0].start < 0.02
    assert signal.spans[-1].stop == pytest.approx(stop, abs=0.03)


OWNER_HZ = 2_402_000_000


def wide_owner(spans: tuple[Span, ...], type_id: str) -> Candidate:
    return Candidate(
        0,
        OWNER_HZ - 1_000_000,
        OWNER_HZ + 1_000_000,
        OWNER_HZ,
        24,
        -30,
        0.001,
        spans,
        origin="detector",
    )


def narrow_piece(index: int, spans: tuple[Span, ...]) -> Candidate:
    return Candidate(
        index,
        OWNER_HZ - 100_000,
        OWNER_HZ + 100_000,
        OWNER_HZ,
        10,
        -40,
        0.002,
        spans,
        origin="burst",
    )


@pytest.mark.parametrize("type_id", ["ble-adv", "dect"])
def test_coarse_survey_row_does_not_leave_a_fragment(tmp_path: Path, type_id: str) -> None:
    iq = mix([], CENTRE, 2_400_000, 0.1, np.random.default_rng(1))
    meta = write_scene(tmp_path, "scene", iq, CENTRE, 2_400_000)
    with Reader(tmp_path, meta) as reader:
        examiner = Examiner(reader, only=[])
        owner = wide_owner((Span(0.5001, 0.5004),), type_id)
        fragment = narrow_piece(1, (Span(0.498, 0.500),))
        findings = {0: [Finding(type_id, 1, Evidence(type_id, Certainty.MEASURED))]}
        assert examiner._covered([owner, fragment], findings, 0.002) == {1}


@pytest.mark.parametrize("type_id", ["ble-adv", "dect"])
def test_sustained_signal_inside_wide_band_stays_visible(tmp_path: Path, type_id: str) -> None:
    iq = mix([], CENTRE, 2_400_000, 0.1, np.random.default_rng(1))
    meta = write_scene(tmp_path, "scene", iq, CENTRE, 2_400_000)
    with Reader(tmp_path, meta) as reader:
        examiner = Examiner(reader, only=[])
        owner = wide_owner((Span(0.5001, 0.5004),), type_id)
        tone = narrow_piece(1, (Span(0.400, 0.600),))
        findings = {0: [Finding(type_id, 1, Evidence(type_id, Certainty.MEASURED))]}
        assert examiner._covered([owner, tone], findings, 0.002) == set()
