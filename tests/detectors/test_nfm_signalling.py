"""Keyed data and signalling alone do not establish narrow FM speech."""

import numpy as np
import pytest

from airsweeper.synth import tones
from airsweeper.synth.analogue import access_tone
from airsweeper.synth.base import Generator, fm
from airsweeper.synth.scene import Placement
from tests.harness import analyse, evidence, one


@pytest.mark.parametrize("mode", ["aprs", "ax25-1200"])
def test_packet_bursts_are_not_voice(mode: str) -> None:
    mistaken = []
    for seed in range(10):
        observed, found = one(mode, 6, seed=seed, detectors=["nfm-voice"])
        assert observed is not None
        assert not [f.error for o in found for f in o.findings if f.error]
        if any(evidence(o, "nfm-voice") for o in found):
            mistaken.append(seed)
    assert not mistaken, f"voice evidence on {mode} seeds {mistaken}"


@pytest.mark.parametrize(
    ("mode", "table", "duration"),
    [
        ("ccir", tones.CCIR, 0.1),
        ("zvei", tones.ZVEI, 0.07),
        ("eea", tones.EEA, 0.04),
        (None, (440, 690, 810, 1310, 2530), 0.08),
    ],
)
@pytest.mark.parametrize("access", [False, True])
def test_stepped_tones_are_not_voice(
    mode: str | None, table: tuple[int, ...], duration: float, access: bool
) -> None:
    def make(rng: np.random.Generator, seconds: float) -> np.ndarray:
        # Use just the tones, with unmodulated gaps instead of the mixed call fixture.
        digits = tones.CALLED if mode else "01234"
        call = tones._five_tone(digits, table, duration)
        count = round(seconds * tones.RATE)
        deviation = 2000 * np.resize(np.r_[np.zeros(7200), call], count)
        if access:
            deviation += 350 * access_tone(rng, count, "ctcss")
        return fm(deviation, tones.RATE)

    source = Generator("steps", tones.RATE, 5500, (0, 0), make)
    found = analyse(
        [Placement(source, 166_050_000, 12)], 166_000_000, 2.0, detectors=["nfm-voice", "selcall"]
    )
    assert found
    assert not [f.error for o in found for f in o.findings if f.error]
    if mode:
        assert any(evidence(o, mode) for o in found)
    # Selective calls are children of nfm-voice, not speech evidence themselves.
    facts = [
        f.evidence.facts
        for o in found
        for f in o.findings
        if f.evidence and f.evidence.type == "nfm-voice"
    ]
    if access:
        assert facts and all("tone" in f and f["carries"] == "idle" for f in facts)
    else:
        assert not facts
