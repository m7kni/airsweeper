"""Voice is named, its access tones are read, and data is not taken for speech."""

from __future__ import annotations

import numpy as np
import pytest

from airsweeper.model import Certainty
from airsweeper.synth.analogue import dcs_bits, nfm
from airsweeper.synth.base import (
    Generator,
    dibits_to_levels,
    fm,
    fsk4,
    gfsk,
    random_bits,
    unit,
)
from airsweeper.synth.scene import Placement
from tests.harness import analyse, assert_named, evidence, one

OWN = ["nfm-voice", "am-voice", "ssb-voice"]


@pytest.mark.parametrize("seed", [1, 2, 3])
@pytest.mark.parametrize(
    ("type_id", "level"),
    [
        ("nfm-voice", Certainty.MEASURED),
        ("am-voice", Certainty.MEASURED),
        ("ssb-voice", Certainty.LIKELY),
    ],
)
def test_named(type_id: str, level: Certainty, seed: int) -> None:
    assert_named(type_id, level, seed=seed, detectors=OWN)


def test_ssb_at_moderate_snr() -> None:
    # Speech shaped to roughly 3 kHz should not measure as the whole filter passband.
    for snr_db in (10, 15):
        widths = []
        for seed in (1, 2, 3):
            observed, _ = one("ssb-voice", snr_db, seed=seed, detectors=OWN)
            assert observed is not None and observed.measurements is not None
            assert not [finding.error for finding in observed.findings if finding.error]
            if observed.named.type == "ssb-voice":
                widths.append(observed.measurements.occupied_hz)
        assert len(widths) >= 2, f"SSB voice missed at {snr_db} dB"
        assert all(1500 <= width <= 3500 for width in widths), widths


@pytest.mark.parametrize("seed", [10007, 10017])
def test_weak_single_sideband(seed: int) -> None:
    observed, _ = one("ssb-voice", 10, seed=seed, detectors=OWN)
    assert observed is not None
    assert not [finding.error for finding in observed.findings if finding.error]
    assert observed.named.type == "ssb-voice"
    assert observed.named.certainty == Certainty.LIKELY


@pytest.mark.parametrize("kind", ["noise", "music", "narrow-fsk"])
def test_single_sideband_lookalikes(kind: str) -> None:
    def make(rng: np.random.Generator, seconds: float) -> np.ndarray:
        size = round(seconds * 48_000)
        if kind == "narrow-fsk":
            return gfsk(random_bits(rng, size // 40), 40, 48_000, 650, 0.4)
        if kind == "noise":
            bins = np.fft.fftfreq(size, 1 / 48_000)
            spectrum = rng.normal(size=size) + 1j * rng.normal(size=size)
            return unit(np.fft.ifft(np.where(abs(bins) < 1350, spectrum, 0)))
        # A sustained instrumental chord with harmonics and a regular beat.
        t = np.arange(size) / 48_000
        chord = np.zeros(size, dtype=np.complex128)
        for note in (330, 415, 494):
            for harmonic in range(1, 6):
                phase = 2 * np.pi * ((note * harmonic - 1400) * t + rng.random())
                chord += np.exp(1j * phase) / np.sqrt(harmonic)
        return unit(chord * (1 + 0.8 * np.cos(4 * np.pi * t)))

    source = Generator(kind, 48_000, 2700, (0, 0), make)
    for seed in (2, 9):
        found = analyse([Placement(source, 144_350_000, 20)], 144_300_000, 3.0, seed, detectors=OWN)
        assert found
        assert not [f.error for o in found for f in o.findings if f.error]
        assert not any(evidence(o, "ssb-voice") for o in found)


@pytest.mark.parametrize("access", ["ctcss", "dcs"])
def test_access_tones(access: str) -> None:
    voice = Generator("v", 48_000, 9000, (0, 0), lambda rng, s: nfm(rng, s, access))
    found = analyse([Placement(voice, 446_050_000, 20.0)], 446_000_000, 3.0, detectors=OWN)
    facts = [e.facts for o in found if (e := evidence(o, "nfm-voice"))]
    assert ("tone" if access == "ctcss" else "code") in facts[0]


def test_code_words_are_the_published_ones() -> None:
    # code 023 is sent as the 23-bit word 0x763813, least significant bit first (TIA-603)
    assert sum(bit << i for i, bit in enumerate(dcs_bits("023"))) == 0x763813


def _data(kind: str) -> Generator:
    def make(rng: np.random.Generator, seconds: float) -> np.ndarray:
        count = round(seconds * 4800)
        if kind == "4fsk":
            return fsk4(dibits_to_levels(random_bits(rng, 2 * count)), 10, 48_000, 648, 0.2)
        if kind == "gfsk":
            return gfsk(random_bits(rng, 2 * count), 5, 48_000, 2400, 0.4)
        tones = np.repeat(np.where(random_bits(rng, count // 4), 1200, 2200), 40)
        audio = np.sin(2 * np.pi * np.cumsum(tones) / 48_000)
        if kind == "am-data":
            return unit((1 + 0.6 * audio).astype(np.complex64))
        return fm(3000 * audio, 48_000)

    return Generator(kind, 48_000, 9000, (0, 0), make)


@pytest.mark.parametrize("kind", ["4fsk", "gfsk", "am-data", "fm-data"])
def test_data_is_not_speech(kind: str) -> None:
    for seed in (1, 2):
        found = analyse(
            [Placement(_data(kind), 446_050_000, 20.0)], 446_000_000, 3.0, seed, detectors=OWN
        )
        assert found
        assert {o.named.type for o in found} == {None}


def test_a_bare_carrier_is_not_speech() -> None:
    observed, _ = one("carrier", detectors=OWN)
    assert observed is not None
    assert observed.named.type is None


@pytest.mark.parametrize(("seed", "centre"), [(0, 127_000_000), (9, 162_000_000)])
def test_pulsed_comb_edges_are_not_speech(seed: int, centre: int) -> None:
    from airsweeper.bench import _scene

    found = analyse(_scene("comb-pulsed", seed), centre, 3.0, seed, detectors=[*OWN, "pulsed-comb"])
    assert any(o.named.type == "comb-pulsed" for o in found)
    assert not [o.named.type for o in found if o.named.type in OWN]


@pytest.mark.parametrize("modulation", ["steady", "pulsed", "am"])
def test_separate_fm_transmissions(modulation: str) -> None:
    def make(rng: np.random.Generator, seconds: float) -> np.ndarray:
        iq = nfm(rng, seconds, "ctcss")
        t = np.arange(iq.size) / 48_000
        iq[t < 1] *= 0.55
        iq[(t >= 1) & (t < 2)] = 0
        if modulation == "am":
            iq *= 1 + 0.6 * np.sin(2 * np.pi * 400 * t)
        if modulation == "pulsed":
            iq[np.sin(2 * np.pi * 500 * t) < 0] = 0
        return iq

    voice = Generator("v", 48_000, 9000, (0, 0), make)
    found = analyse([Placement(voice, 446_050_000, 25)], 446_000_000, 3.0, detectors=OWN)
    assert found
    assert any(evidence(o, "nfm-voice") for o in found) == (modulation == "steady")
