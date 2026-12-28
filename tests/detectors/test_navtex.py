"""NAVTEX on invented SITOR-B transmissions only."""

from __future__ import annotations

import numpy as np
import pytest

from airsweeper.detectors.navtex import bulletin
from airsweeper.model import Certainty
from airsweeper.synth import generators
from airsweeper.synth.navtex import sequence
from airsweeper.synth.scene import Placement
from tests.harness import analyse, evidence


@pytest.mark.parametrize("frequency", [490_000, 518_000])
def test_bulletin_without_content(frequency: int) -> None:
    placed = [Placement(generators()["navtex"], frequency, 12.0)]
    observations = analyse(
        placed,
        550_000,
        6.0,
        rate_hz=250_000,
        detectors=["navtex", "dsc-mf"],
        store_content_for=("navtex",),
    )
    [observed] = [o for o in observations if o.named.type == "navtex"]
    found = evidence(observed, "navtex")
    assert found is not None and found.certainty == Certainty.DECODED
    assert found.content == ()
    assert found.facts == {"carries": "data"}
    assert evidence(observed, "dsc-mf") is None


def test_repair_only_an_erasure() -> None:
    bits = np.array(sequence(np.random.default_rng(1)), np.uint8)
    start = 20 * 7
    # The CCIR 476 Z word and its repeat, separated by four other words.
    for at in (start, start + 35):
        assert bits[at : at + 7].tolist() == [1, 1, 0, 0, 0, 1, 1]
    assert bulletin(bits[3:])
    bits[start] ^= 1
    assert bulletin(bits)
    bits[start + 35] ^= 1
    assert not bulletin(bits)
    bits[start + 35] ^= 1
    bits[start + 2] ^= 1  # now two legal but conflicting words
    assert not bulletin(bits)


def test_header_alone_and_wrong_end_are_not_bulletins() -> None:
    bits = np.array(sequence(np.random.default_rng(2)), np.uint8)
    end = 20 * 7 + 19 * 14
    assert not bulletin(bits[:end])
    for at in (end, end + 35):
        bits[at : at + 7] = [1, 1, 0, 0, 0, 1, 1]
    assert not bulletin(bits)


def test_framing_without_redundancy_is_not_enough() -> None:
    bits = np.array(sequence(np.random.default_rng(3)), np.uint8)
    # Every direct word is correct, but just seven of the first sixteen repeats survive.
    bits[20 * 7 + 35 : 20 * 7 + 35 + 9 * 14 : 14] ^= 1
    assert not bulletin(bits)
    assert not bulletin(np.random.default_rng(4).integers(0, 2, 100_000, dtype=np.uint8))


def test_dsc_on_the_same_tones_is_not_navtex() -> None:
    placed = [Placement(generators()["dsc-mf"], 490_000, 20.0)]
    observations = analyse(placed, 550_000, 10.0, rate_hz=250_000, detectors=["navtex", "dsc-mf"])
    assert any(o.named.type == "dsc-mf" for o in observations)
    assert not any(f.error or f.detector == "navtex" for o in observations for f in o.findings)
