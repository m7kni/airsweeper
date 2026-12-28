"""Broadcast signalling through the sweep examiner. Never publish identities or labels."""

import numpy as np
import pytest

from airsweeper import dab_fic, dvbt2_p1
from airsweeper.model import Certainty
from airsweeper.synth import ofdm
from airsweeper.synth.base import Bits, Generator
from airsweeper.synth.scene import Placement, mix
from tests.harness import analyse, evidence

CENTRE = 600_000_000


def _measure(signal: Generator, rate: int):
    found = analyse([Placement(signal, CENTRE + 12345, 20)], CENTRE, 0.49, 41, rate, ["ofdm"])
    assert not [f.error for o in found for f in o.findings if f.error]
    (reading,) = [e for o in found if (e := evidence(o, signal.type))]
    assert reading.certainty == Certainty.MEASURED
    assert not reading.content
    return reading.facts


def test_dab_label_fields_before_redaction() -> None:
    samples = ofdm.dab(np.random.default_rng(23), 0.15)
    steps = dab_fic._symbols(samples)
    assert steps is not None
    first = dab_fic._uncode(steps)[0].tobytes()
    (kind, info), (label_kind, label) = dab_fic._groups(first)
    assert (kind, info[:3]) == (0, b"\x00\xf0\xf1")
    assert label_kind == 1
    assert dab_fic._label(label) == (0, b"\xf0\xf1", b"TEST1           ")
    assert dab_fic.read(samples) == {"fic_blocks": 12, "ensemble_label": "present"}
    assert not dab_fic.read(samples[:1000])


def test_dab_offset_includes_whole_carriers() -> None:
    generator = Generator("dab", ofdm.DAB_HZ, 1_536_000, (0, 0), ofdm.dab)
    samples = mix(
        [Placement(generator, CENTRE + 5350, 20)],
        CENTRE,
        2_048_000,
        0.15,
        np.random.default_rng(41),
    )
    assert dab_fic.read(samples) == {"fic_blocks": 12, "ensemble_label": "present"}


def test_mismatched_ensemble_and_other_network_labels(monkeypatch: pytest.MonkeyPatch) -> None:
    original = ofdm._fib

    def block(groups: list[int]) -> Bits:
        if groups:
            groups[2] ^= 1  # FIG 0/0 now refers to a different ensemble from FIG 1/0.
        else:
            groups = [0x35, 9, 0x12, 0x34, *b"SYNTH SERVICE   ", 0xFE, 0]
        return original(groups)

    monkeypatch.setattr(ofdm, "_fib", block)
    samples = ofdm.dab(np.random.default_rng(17), 0.15)
    assert dab_fic.read(samples) == {"fic_blocks": 12}


def test_seven_mhz_p1() -> None:
    signal = Generator(
        "dvb-t2", 8e6, 6_800_000, (0, 0), lambda rng, s: ofdm.dvb_t2(rng, s * 0.875, 32768)
    )
    facts = _measure(signal, 10_000_000)
    assert (facts["p1_s1"], facts["p1_s2"]) == ("000", "1110")


def test_wrong_s2_never_follows_the_prefix() -> None:
    samples = np.pad(ofdm._p1(16384), (512, 1536))
    assert dvbt2_p1.read(samples, "32k") is None
    assert dvbt2_p1.read(samples, "16k") == "1000"


@pytest.mark.parametrize("damaged", [False, True])
def test_dab_fic(monkeypatch: pytest.MonkeyPatch, damaged: bool) -> None:
    original = ofdm._fib

    def block(groups: list[int]) -> Bits:
        if not groups:
            groups = [0x35, 1, 0x12, 0x34, *b"SYNTH SERVICE   ", 0xFE, 0]
        bits = original(groups)
        if damaged:
            bits[-1] ^= 1
        return bits

    monkeypatch.setattr(ofdm, "_fib", block)
    facts = _measure(Generator("dab", ofdm.DAB_HZ, 1_536_000, (0, 0), ofdm.dab), 2_400_000)
    keys = {"mode", "spacing_hz", "prefix_ratio", "nulls", "sync_ms"}
    if not damaged:
        assert facts["fic_blocks"] == 12
        assert facts["ensemble_label"] == "present"
        assert facts["service_labels"] == 1
        keys.update(("fic_blocks", "ensemble_label", "service_labels"))
    assert set(facts) == keys


@pytest.mark.parametrize(("size", "s2"), [(16384, "1000"), (32768, "1110")])
@pytest.mark.parametrize("damaged", [False, True])
def test_dvb_t2_signalling(
    monkeypatch: pytest.MonkeyPatch, size: int, s2: str, damaged: bool
) -> None:
    if damaged:
        # Keep the C-A-B repetition but replace the S1 sequence.
        monkeypatch.setattr(ofdm, "_S1", "0" * 16)
    signal = Generator(
        "dvb-t2", ofdm.ELEMENT_HZ, 7_770_000, (0, 0), lambda rng, s: ofdm.dvb_t2(rng, s, size)
    )
    facts = _measure(signal, 10_000_000)
    assert facts["mode"] == f"{size // 1024}k"
    assert "preambles" in facts
    if damaged:
        assert "p1_s1" not in facts and "p1_s2" not in facts
    else:
        assert facts["p1_s1"] == "000"
        assert facts["p1_s2"] == s2
