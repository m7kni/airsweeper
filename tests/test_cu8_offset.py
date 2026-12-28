"""Near-centre survey names on invented unsigned samples."""

from dataclasses import replace
from pathlib import Path

import numpy as np
import pytest

from airsweeper.examine import Examiner
from airsweeper.sigmf import Reader, archive, export_pair
from airsweeper.survey import make_survey
from airsweeper.synth import generators
from airsweeper.synth.base import Generator
from airsweeper.synth.fourfsk import BS_DATA, DATA_IDLE, IDLE, dmr_data, dmr_downlink, dmr_iq
from airsweeper.synth.scene import Placement, mix, write_scene
from airsweeper.taxonomy import load
from tests.helpers import CENTRE, RATE


def idle(rng: np.random.Generator, seconds: float) -> np.ndarray:
    slots = [dmr_data(DATA_IDLE, IDLE, BS_DATA)] * int(np.ceil(seconds / 0.06))
    return dmr_iq(dmr_downlink(rng, slots, slots))[: round(seconds * 48_000)]


@pytest.mark.parametrize("steps", [0, 0.5, 1, 2])
@pytest.mark.parametrize("kind", ["dmr", "carrier"])
def test_cu8_near_centre(tmp_path: Path, steps: float, kind: str) -> None:
    source = Generator("idle", 48_000, 7600, (0, 0), idle) if kind == "dmr" else generators()[kind]
    iq = mix([Placement(source, CENTRE + 1000, 18)], CENTRE, RATE, 2, np.random.default_rng(1))
    iq += steps * (1 + 1j) / 127.5
    meta = write_scene(tmp_path, "scene", iq, CENTRE, RATE, format_="cu8")
    with Reader(tmp_path, meta) as reader:
        result = Examiner(reader, only=["artefacts", "fourfsk", "carrier"], taxonomy=load()).run()
    assert [o.named.type for o in result.observations] == [kind]


def test_cu8_centre_carrier_survives(tmp_path: Path) -> None:
    placed = [Placement(generators()["carrier"], CENTRE, 25)]
    iq = mix(placed, CENTRE, RATE, 1, np.random.default_rng(2))
    meta = write_scene(tmp_path, "scene", iq, CENTRE, RATE, format_="cu8")
    with Reader(tmp_path, meta) as reader:
        result = Examiner(reader, only=["artefacts", "carrier"], taxonomy=load()).run()
    assert [o.named.type for o in result.observations] == ["centre-spike"]


@pytest.mark.parametrize(("steps", "phase", "depth"), [(0.4, 0.6, 0.4), (1.5, 2.1, 0.15)])
def test_cu8_centre_am_tone_keeps_carrier(
    tmp_path: Path, steps: float, phase: float, depth: float
) -> None:
    iq = mix([], CENTRE, RATE, 1, np.random.default_rng(5))
    tone = np.cos(2 * np.pi * 2300 * np.arange(iq.size) / RATE)
    amplitude = steps / 127.5
    iq += amplitude * np.exp(1j * phase) * (1 + depth * tone)
    meta = write_scene(tmp_path, "am", iq, CENTRE, RATE, format_="cu8")
    with Reader(tmp_path, meta) as reader:
        survey = make_survey(reader)
    assert survey.mean_db[survey.index(CENTRE)] == pytest.approx(20 * np.log10(amplitude), abs=1)


@pytest.mark.parametrize(("depth", "lag"), [(0.0, 0.0), (0.55, 0.0), (0.45, np.pi / 2)])
def test_cu8_centre_fm_tone_keeps_carrier(tmp_path: Path, depth: float, lag: float) -> None:
    iq = mix([], CENTRE, RATE, 1, np.random.default_rng(8))
    angle = 2 * np.pi * 2300 * np.arange(iq.size) / RATE
    # One radian of phase swing. A quarter-cycle envelope shift makes sidebands unequal.
    envelope = 1 + depth * np.sin(angle + lag)
    signal = envelope * np.exp(1j * (np.sin(angle) + 0.9)) / 127.5
    iq += signal
    meta = write_scene(tmp_path, "fm", iq, CENTRE, RATE, format_="cu8")
    with Reader(tmp_path, meta) as reader:
        survey = make_survey(reader)
    expected_db = 20 * np.log10(abs(signal.mean()))
    assert survey.mean_db[survey.index(CENTRE)] == pytest.approx(expected_db, abs=1)


def test_cu8_bias_does_not_cross_a_gap(tmp_path: Path) -> None:
    placed = [Placement(generators()["carrier"], CENTRE + 1000, 18, seconds=0.5)]
    iq = mix(placed, CENTRE, RATE, 1, np.random.default_rng(6))
    iq[: RATE // 2] += (1 + 1j) / 127.5
    meta = write_scene(tmp_path, "gap", iq, CENTRE, RATE, format_="cu8")
    meta = replace(meta, gaps=((RATE // 2, 100),), dropped=100)
    with Reader(tmp_path, meta) as reader:
        survey = make_survey(reader)
    # The second capture contains noise only. Subtracting the first bias creates a line.
    assert survey.waterfall_db[-1, survey.index(CENTRE)] < -60


@pytest.mark.parametrize("kind", ["carrier", "am", "fm"])
def test_cu8_delayed_shifted_signal(tmp_path: Path, kind: str) -> None:
    iq = mix([], CENTRE, RATE, 1, np.random.default_rng(9))
    # A short late transmission, with quiet rows on both sides.
    t = np.arange(RATE // 5) / RATE
    tone = np.sin(2 * np.pi * 2300 * t)
    modulation = {"carrier": 1, "am": 1 + 0.4 * tone, "fm": np.exp(1j * tone)}[kind]
    iq[RATE // 2 : 7 * RATE // 10] += 0.003 * modulation * np.exp(2j * np.pi * 1000 * t)
    iq += (1 - 1j) / 127.5
    meta = write_scene(tmp_path, kind, iq, CENTRE, RATE, format_="cu8")
    with Reader(tmp_path, meta) as reader:
        survey = make_survey(reader)
        prepared = make_survey(reader, burst_map=False)
    centre = survey.index(CENTRE)
    assert survey.waterfall_db[0, centre] < -60
    assert survey.waterfall_db[-1, centre] < -60
    assert survey.waterfall_db[5, centre + 1] > -56
    np.testing.assert_array_equal(prepared.waterfall_db, survey.waterfall_db)
    assert survey.bursts is not None
    assert survey.bursts[:20, survey.bursts.shape[1] // 2].mean() < 55


@pytest.mark.parametrize("kind", ["am", "fm"])
def test_cu8_delayed_centre_signal(tmp_path: Path, kind: str) -> None:
    iq = mix([], CENTRE, RATE, 1, np.random.default_rng(10))
    t = np.arange(RATE // 2) / RATE
    tone = np.sin(2 * np.pi * 2300 * t)
    modulation = 1 + 0.4 * tone if kind == "am" else np.exp(1j * tone)
    iq[RATE // 2 :] += modulation / 127.5
    # Simultaneous independent energy is not enough to prove a stable bias.
    iq[RATE // 2 :] += 0.012 * np.exp(2j * np.pi * 1000 * t)
    meta = write_scene(tmp_path, kind, iq, CENTRE, RATE, format_="cu8")
    with Reader(tmp_path, meta) as reader:
        survey = make_survey(reader)
    assert survey.waterfall_db[0, survey.index(CENTRE)] < -60
    assert survey.dc == 0j


def test_cu8_first_row_is_not_a_stable_bias(tmp_path: Path) -> None:
    placed = [Placement(generators()["carrier"], CENTRE + 1000, 18, seconds=0.1)]
    iq = mix(placed, CENTRE, RATE, 1, np.random.default_rng(11))
    iq[: RATE // 10] += (1 + 1j) / 127.5
    meta = write_scene(tmp_path, "transient", iq, CENTRE, RATE, format_="cu8")
    with Reader(tmp_path, meta) as reader:
        survey = make_survey(reader)
    assert survey.waterfall_db[-1, survey.index(CENTRE)] < -60


def test_cu8_rotating_line_is_not_a_fixed_offset(tmp_path: Path) -> None:
    placed = [Placement(generators()["carrier"], CENTRE - 1000, 18)]
    iq = mix(placed, CENTRE, RATE, 1, np.random.default_rng(12))
    iq += np.exp(1j * np.arange(iq.size) / RATE) / 127.5
    meta = write_scene(tmp_path, "rotating", iq, CENTRE, RATE, format_="cu8")
    with Reader(tmp_path, meta) as reader:
        survey = make_survey(reader)
    assert survey.waterfall_db[:, survey.index(CENTRE)].min() > -45


def test_cu8_adjusted_spectra_match_direct_subtraction(tmp_path: Path) -> None:
    placed = [Placement(generators()["carrier"], CENTRE - 1000, 18, start_s=0.3)]
    iq = mix(placed, CENTRE, RATE, 1, np.random.default_rng(13))
    iq += (2 + 2j) / 127.5
    meta = write_scene(tmp_path, "shift", iq, CENTRE, RATE, format_="cu8")
    with Reader(tmp_path, meta) as reader:
        survey = make_survey(reader)
        corrected = reader.read(0, meta.samples) - survey.dc
    assert survey.dc * 127.5 == pytest.approx(2 + 2j, abs=0.02)
    reference = write_scene(tmp_path, "direct", corrected, CENTRE, RATE, format_="cf32_le")
    with Reader(tmp_path, reference) as reader:
        direct = make_survey(reader)
    # One storage step for rounding in half precision and the half-dB burst map.
    np.testing.assert_allclose(survey.waterfall_db, direct.waterfall_db, atol=0.0625)
    assert survey.bursts is not None and direct.bursts is not None
    np.testing.assert_allclose(survey.bursts, direct.bursts, atol=1)


def test_cu8_analysis_preserves_clipping_and_bytes(tmp_path: Path) -> None:
    placed = [Placement(generators()["carrier"], CENTRE + 1000, 18)]
    iq = mix(placed, CENTRE, RATE, 1, np.random.default_rng(3))
    iq += (2 - 2j) / 127.5
    # Balance the rails so that clipping does not change the measured bias.
    iq[::200] = 1 - 1j
    iq[100::200] = -1 + 1j
    meta = write_scene(tmp_path, "scene", iq, CENTRE, RATE, format_="cu8")
    original = (tmp_path / meta.file).read_bytes()
    with Reader(tmp_path, meta) as reader:
        survey = make_survey(reader, burst_map=False)
    assert survey.clip == pytest.approx(0.01, abs=1e-6)
    stored = archive(tmp_path, meta, survey.noise_rms(), lossless=False)
    with Reader(tmp_path, stored) as reader:
        assert reader.raw(0, meta.samples).tobytes() == original
        exported = export_pair(reader, tmp_path / "out", "copy")
    assert (tmp_path / "out" / exported.file).read_bytes() == original
