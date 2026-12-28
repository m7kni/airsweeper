"""What the receiver makes itself."""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest

from airsweeper.examine import Examiner
from airsweeper.model import Certainty, Evidence
from airsweeper.naming import name
from airsweeper.sigmf import Reader
from airsweeper.synth import generators
from airsweeper.synth.base import Generator, tdma
from airsweeper.synth.scene import Placement, mix, write_scene
from airsweeper.taxonomy import load
from tests.harness import analyse

CENTRE = 433_000_000


def test_centre_spike_only_at_the_centre() -> None:
    carrier = generators()["carrier"]
    placed = [Placement(carrier, CENTRE, 25.0), Placement(carrier, CENTRE + 90_000, 25.0)]
    found = analyse(placed, CENTRE, 2.0, detectors=["artefacts"])
    assert [o.named.type for o in found] == ["centre-spike", None]


@pytest.mark.parametrize("rate_hz", [2_400_000, 3_000_000, 6_000_000])
@pytest.mark.parametrize(
    ("kind", "hz", "detector", "expected"),
    [
        ("ils", 109_900_000, "ils", "ils"),
        ("dpmr", 446_100_000, "fourfsk", "dpmr"),
        ("rtty", 28_080_000, "rtty", "rtty"),
        ("am-voice", 130_500_000, "am-voice", "am-voice"),
        ("nfm-voice", 446_100_000, "nfm-voice", "nfm-voice"),
        ("carrier", CENTRE, "artefacts", "centre-spike"),
    ],
)
def test_centre_spike_requires_unmodulated_line(
    kind: str, hz: int, detector: str, expected: str, rate_hz: int
) -> None:
    make = generators()[kind]
    found = analyse(
        [Placement(make, hz, 25.0)],
        hz,
        max(2.0, make.min_seconds),
        rate_hz=rate_hz,
        detectors=["artefacts", detector],
    )
    assert [o.named.type for o in found] == [expected], "wrong name at the recording centre"
    spikes = [
        f.evidence
        for o in found
        for f in o.findings
        if f.evidence and f.evidence.type == "centre-spike"
    ]
    assert bool(spikes) == (kind == "carrier")


def test_centre_spike_is_more_specific_than_carrier(tmp_path: Path) -> None:
    carrier = generators()["carrier"]
    rate = 6_000_000
    iq = mix([Placement(carrier, CENTRE, 25.0)], CENTRE, rate, 2.0, np.random.default_rng(1))
    meta = write_scene(tmp_path, "centre", iq, CENTRE, rate)
    with Reader(tmp_path, meta) as reader:
        found = Examiner(reader, only=["artefacts", "carrier"], taxonomy=load()).run().observations
    assert [o.named.certainty for o in found] == [Certainty.MEASURED]
    assert [o.named.type for o in found] == ["centre-spike"], "bare carrier hid the centre spike"


def test_centre_spike_width_does_not_grow_with_survey_bins() -> None:
    carrier = generators()["carrier"]
    placed = [
        Placement(carrier, CENTRE, 55.0),
        Placement(carrier, CENTRE - 4700, 35.0),
        Placement(carrier, CENTRE + 4700, 35.0),
    ]
    found = analyse(placed, CENTRE, 0.6, rate_hz=7_000_000, detectors=["artefacts"])
    middle = min(found, key=lambda o: abs(o.candidate.centre_hz - CENTRE))
    assert middle.named.type is None, "a wide candidate is not a centre spike"


@pytest.mark.parametrize(
    ("certainty", "expected"),
    [(Certainty.LIKELY, "centre-spike"), (Certainty.MEASURED, "ils")],
)
def test_centre_spike_with_stored_signal_evidence(certainty: Certainty, expected: str) -> None:
    named = name(
        [Evidence("centre-spike", Certainty.MEASURED, 1.0), Evidence("ils", certainty, 0.5)],
        load().uncapped(),
    )
    assert (named.type, named.disputed) == (expected, False)


def test_image_switches_with_its_original(tmp_path: Path) -> None:
    def make(rng: np.random.Generator, seconds: float) -> np.ndarray:
        carrier = np.ones(round(seconds * 48_000), np.complex64)
        return tdma(carrier, 48_000, 0.12, 0.31)

    keyed = Generator("keyed", 48_000, 2000, (0, 0), make)
    rng = np.random.default_rng(2)
    iq = mix([Placement(keyed, CENTRE + 300_000, 50.0)], CENTRE, 2_400_000, 3.0, rng)
    iq = iq + 0.02 * np.conj(iq)  # unequal I and Q, 34 dB down
    meta = write_scene(tmp_path, "image", iq.astype(np.complex64), CENTRE, 2_400_000)
    with Reader(tmp_path, meta) as reader:
        found = Examiner(reader, only=["artefacts"]).run().observations
    named = {o.candidate.centre_hz > CENTRE: o.named for o in found}
    assert named[True].type is None
    assert named[False].type == "image"


def test_overload_is_reported(tmp_path: Path) -> None:
    rng = np.random.default_rng(2)
    carrier = Placement(generators()["carrier"], CENTRE + 300_000, 60.0)
    iq = mix([carrier], CENTRE, 2_400_000, 1.0, rng, noise_rms=0.05)
    meta = write_scene(tmp_path, "loud", iq, CENTRE, 2_400_000)
    with Reader(tmp_path, meta) as reader:
        analysis = Examiner(reader, only=["artefacts"]).run()
    assert analysis.clip > 0.1
    names = {o.named.type: o.named.certainty for o in analysis.observations}
    assert names["overload"] == Certainty.MEASURED


def test_the_skirt_of_a_strong_signal_is_not_a_signal() -> None:
    strong, weak = generators()["tetra-down"], generators()["carrier"]
    centre = 393_000_000
    seen = analyse(
        [Placement(strong, centre + 100_000, 45.0), Placement(weak, centre + 130_000, 15.0)],
        centre,
        2.0,
        detectors=["artefacts"],
    )
    near = [o for o in seen if abs(o.candidate.centre_hz - centre - 130_000) < 3000]
    assert [o.named.type for o in near] == ["spill"]
