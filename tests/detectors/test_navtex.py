"""NAVTEX on invented SITOR-B transmissions only."""

from __future__ import annotations

from dataclasses import replace

import numpy as np
import pytest

from airsweeper.detectors.navtex import bulletin
from airsweeper.model import Certainty
from airsweeper.synth import generators
from airsweeper.synth.base import IQ, fm
from airsweeper.synth.navtex import RATE, sequence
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


@pytest.mark.parametrize(
    ("direct", "repeat", "count", "expected"),
    [
        (0x66, 0x0F, 4, True),
        (0x0F, 0x66, 4, False),
        (0x66, 0x0F, 1, False),
        (0x66, 0x0F, 21, False),
        (0x66, 0x74, 4, False),
        (0x74, 0x0F, 4, False),
        (0x66, 0x66, 4, False),
    ],
)
def test_break_in_traffic(direct, repeat, count, expected):
    words = np.array(sequence(np.random.default_rng(4)), np.uint8).reshape(-1, 7)
    # Insert complete DX and RX slots separately, keeping the 350 ms delay.
    shift = np.arange(7)
    dx = np.tile((direct >> shift) & 1, (count, 1))
    rx = np.tile((repeat >> shift) & 1, (count, 1))
    start = 25
    stream = np.empty((len(words) + 2 * count, 7), np.uint8)
    stream[::2] = np.insert(words[::2], start, dx, axis=0)
    stream[1::2] = np.insert(words[1::2], start + 2, rx, axis=0)
    assert bulletin(stream.ravel()) is expected, "unexpected bulletin with traffic break"


@pytest.mark.parametrize("damage", ["none", "erasure", "truncated"])
def test_long_bulletin_requires_checked_body_and_end(damage: str) -> None:
    def long_bulletin(rng: np.random.Generator, seconds: float) -> IQ:
        # Extend the four-word test pattern, rebuilding the 350 ms delayed copies.
        bits = np.array(sequence(rng), np.uint8).reshape(-1, 7)
        words = np.vstack((bits[20:46:2], np.tile(bits[46:54:2], (38, 1)), bits[54:70:2]))
        sent = np.empty((2 * len(words) + 4, 7), np.uint8)
        sent[:-4:2] = words
        sent[5::2] = words
        sent[1:5:2] = bits[1]
        sent[-4::2] = bits[0]
        if damage == "erasure":
            sent[[100, 105], 0] ^= 1
        if damage == "truncated":
            sent = sent[:-32]
        tones = np.where(np.repeat(np.vstack((bits[:20], sent)), RATE // 100), -85.0, 85.0)
        iq = np.zeros(round(seconds * RATE), np.complex64)
        iq[: tones.size] = fm(tones, RATE)
        return iq

    gen = replace(generators()["navtex"], make=long_bulletin)
    obs = analyse(
        [Placement(gen, 518_000, 24.0)],
        514_000,
        34.0,
        rate_hz=48_000,
        detectors=["navtex", "navtex-long"],
        store_content_for=("navtex",),
    )
    assert not any(f.error for o in obs for f in o.findings)
    found = [e for o in obs if (e := evidence(o, "navtex"))]
    if damage == "none":
        assert found, "complete NAVTEX bulletin outlasted the channel window"
        assert all(
            e.certainty == Certainty.DECODED and not e.content and e.facts == {"carries": "data"}
            for e in found
        )
    else:
        assert not found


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
