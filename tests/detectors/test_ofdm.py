"""DAB, DVB-T, DVB-T2 and unlisted OFDM: named at 20 dB, and nothing else is."""

from __future__ import annotations

import tracemalloc
from pathlib import Path

import numpy as np
import pytest

from airsweeper.detectors.base import SliceSubject
from airsweeper.detectors.ofdm import Piece, p1_symbols
from airsweeper.model import Certainty
from airsweeper.sigmf import Reader
from airsweeper.survey import make_survey
from airsweeper.synth import generators, ofdm
from airsweeper.synth.base import IQ, Bits, Generator, bits_of, crc, fm, speech, unit
from airsweeper.synth.ofdm import ELEMENT_HZ, dvb_t, dvb_t2
from airsweeper.synth.scene import Placement, mix, write_scene
from tests.harness import analyse, assert_named, evidence

OWN = ["ofdm"]
CENTRE = 600_000_000


def narrow(kind: str) -> Generator:
    def make(rng: np.random.Generator, seconds: float) -> IQ:
        count = round(seconds * 48_000)
        if kind == "carrier":
            return np.ones(count, np.complex64)
        audio = speech(rng, count, 48_000)
        return fm(audio * 2500, 48_000) if kind == "fm" else unit(1 + 0.8 * audio + 0j)

    return Generator(kind, 48_000, 8000, (0, 0), make)


def repeated_pulses(length: int) -> Generator:
    """Interference that sends the same burst every millisecond."""

    def make(rng: np.random.Generator, seconds: float) -> IQ:
        burst = np.zeros(2400, np.complex64)
        burst[:length] = rng.standard_normal((length, 2)) @ np.array([1, 1j])
        return unit(np.tile(burst, round(seconds * 1000)))

    return Generator("pulses", 2_400_000, 2_000_000, (0, 0), make)


def names(placements: list[Placement], seconds: float = 1.0, seed: int = 1, rate: int = 2_400_000):
    found = analyse(placements, CENTRE, seconds, seed, rate, OWN)
    assert not [f.error for o in found for f in o.findings if f.error]
    return [f.evidence.type for o in found for f in o.findings if f.evidence]


@pytest.mark.parametrize("type_id", ["dab", "dvb-t", "dvb-t2", "ofdm"])
@pytest.mark.parametrize("seed", [1, 2])
def test_named_at_20_db(type_id: str, seed: int) -> None:
    observed = assert_named(type_id, Certainty.MEASURED, seed=seed, detectors=OWN)
    assert observed.named.type == type_id


def test_dab_facts_follow_the_standard() -> None:
    found = evidence(assert_named("dab", Certainty.MEASURED, detectors=OWN), "dab")
    assert found is not None
    assert found.facts["spacing_hz"] == 1000
    assert found.facts["prefix_ratio"] == pytest.approx(504 / 2048, abs=1e-3)
    assert found.facts["sync_ms"] == 96


@pytest.mark.parametrize(("is_8k", "guard"), [(True, 32), (True, 4), (False, 32), (False, 8)])
def test_dvb_t_mode_and_guard_interval(is_8k: bool, guard: int) -> None:
    signal = Generator(
        "dvb-t", ELEMENT_HZ, 7_610_000, (0, 0), lambda rng, s: dvb_t(rng, s, guard, is_8k)
    )
    found = analyse([Placement(signal, CENTRE, 20)], CENTRE, 1.0, detectors=OWN)
    kept = [e for o in found if (e := evidence(o, "dvb-t"))]
    assert len(kept) == 1
    assert kept[0].facts["mode"] == ("8k" if is_8k else "2k")
    assert kept[0].facts["prefix_ratio"] == pytest.approx(1 / guard, abs=1e-3)


@pytest.mark.parametrize("is_8k", [False, True])
@pytest.mark.parametrize("damaged", [False, True])
def test_dvb_t_checked_parameters(
    monkeypatch: pytest.MonkeyPatch, is_8k: bool, damaged: bool
) -> None:
    original = ofdm._tps_block

    def signalling(frame: int, guard: int, large: bool) -> Bits:
        # ETSI EN 300 744 section 4.6.2: include a cell byte and select rate 3/4.
        block = original(frame, guard, large)
        block[17:23] = bits_of(31, 6)
        block[30:33] = bits_of(2, 3)
        block[40:48] = bits_of(7 if frame % 2 else 9, 8)
        block[54:] = bits_of(crc(block[1:54], 0x377, 14), 14)
        if damaged:
            block[-1] ^= 1
        return block

    monkeypatch.setattr(ofdm, "_tps_block", signalling)
    signal = Generator(
        "dvb-t", ELEMENT_HZ, 7_610_000, (0, 0), lambda rng, s: dvb_t(rng, s, 32, is_8k)
    )
    found = analyse([Placement(signal, CENTRE, 20)], CENTRE, 0.32, 41, 10_000_000, OWN)
    (reading,) = [e for o in found if (e := evidence(o, "dvb-t"))]
    assert reading.certainty == Certainty.MEASURED
    assert not reading.content
    keys = {"mode", "prefix_ratio", "spacing_hz"}
    if not damaged:
        assert reading.facts["code_rate"] == "3/4"
        blocks = reading.facts["blocks"]
        assert isinstance(blocks, int) and 2 <= blocks <= 4
        keys.update(("code_rate", "blocks"))
    assert set(reading.facts) == keys


def test_p1_scan_working_memory(tmp_path: Path) -> None:
    # Two frames at low SNR. Budget 96 bytes per 1.9 MS/s sample for the
    # entire scan including the cut, excluding synthesis and the shared piece.
    seconds = 0.45
    rate = 2_400_000
    signal = Placement(generators()["dvb-t2"], CENTRE, 5)
    iq = mix([signal], CENTRE, rate, seconds, np.random.default_rng(1))
    meta = write_scene(tmp_path, "scene", iq, CENTRE, rate)
    with Reader(tmp_path, meta) as reader:
        piece = Piece(SliceSubject(make_survey(reader), (), reader), 0, seconds)
        tracemalloc.start()
        try:
            times = p1_symbols(piece, CENTRE, 7_770_000)
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
    first, second = times
    assert second - first == pytest.approx(0.21694, abs=0.00005)
    assert peak < 96 * round(seconds * 1_900_000), "P1 scan exceeds working memory budget"


def test_dvb_t2_finds_the_preamble_of_every_frame() -> None:
    signal = Generator(
        "dvb-t2", ELEMENT_HZ, 7_770_000, (0, 0), lambda rng, s: dvb_t2(rng, s, 32768)
    )
    found = analyse([Placement(signal, CENTRE, 20)], CENTRE, 1.0, detectors=OWN)
    kept = [e for o in found if (e := evidence(o, "dvb-t2"))]
    assert len(kept) == 1
    # 2,048 T for P1 and 60 symbols of 32,768 T with a guard interval of 1/128
    assert kept[0].facts["sync_ms"] == pytest.approx(216.94, abs=0.05)


def test_wide_slice_shows_true_edges_and_7_mhz_channels() -> None:
    signal = Generator(
        "dvb-t", 8e6, 6_660_000, (0, 0), lambda rng, s: dvb_t(rng, s * 0.875, 16, True)
    )
    found = analyse([Placement(signal, CENTRE, 20)], CENTRE, 1.0, 1, 10_000_000, OWN)
    kept = [o for o in found if evidence(o, "dvb-t")]
    assert len(kept) == 1
    reading = evidence(kept[0], "dvb-t")
    assert reading is not None and reading.facts["code_rate"] == "2/3"
    assert kept[0].candidate.width_hz == pytest.approx(6_660_000, rel=0.03)
    assert kept[0].candidate.centre_hz == pytest.approx(CENTRE, abs=30_000)


def test_nothing_in_noise() -> None:
    assert names([]) == []


@pytest.mark.parametrize("kind", ["fm", "am", "carrier"])
def test_nothing_on_narrow_signals(kind: str) -> None:
    assert names([Placement(narrow(kind), CENTRE + 100_000, 40)]) == []


@pytest.mark.parametrize("length", [5, 200, 1200])
def test_nothing_on_a_burst_that_repeats(length: int) -> None:
    assert names([Placement(repeated_pulses(length), CENTRE, 25)]) == []


@pytest.mark.parametrize("type_id", ["gsm", "lte", "nr"])
def test_nothing_on_mobile_networks(type_id: str) -> None:
    assert names([Placement(generators()[type_id], CENTRE, 20)]) == []
