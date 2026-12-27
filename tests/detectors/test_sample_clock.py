"""Clock evidence must survive a channel cut without hiding ordinary carriers."""

import json
import sqlite3
from contextlib import closing
from pathlib import Path

import numpy as np
import pytest

from airsweeper.channel import Channel
from airsweeper.cli import main
from airsweeper.detectors.base import Context
from airsweeper.detectors.sample_clock import SampleClock
from airsweeper.examine import Examiner
from airsweeper.model import Candidate, Certainty, Span
from airsweeper.sigmf import Reader
from airsweeper.synth.sample_clock import clock_line
from airsweeper.synth.scene import mix, write_scene


@pytest.mark.parametrize(
    ("depth", "expected", "certainty"),
    [(0.02, "sample-clock-line", Certainty.LIKELY), (0.0, "carrier", Certainty.MEASURED)],
)
def test_clock_line_with_default_detectors(
    tmp_path: Path, depth: float, expected: str, certainty: Certainty
) -> None:
    rate, centre = 512_000, 320_000_000
    iq = mix([], centre, rate, 2, np.random.default_rng(42))
    iq += clock_line(rate, 2, rate // 10, depth=depth)
    meta = write_scene(tmp_path, "tone", iq, centre, rate)
    with Reader(tmp_path, meta) as reader:
        (line,) = Examiner(reader).run().observations
    evidence = {f.evidence.type: f.evidence.certainty for f in line.findings if f.evidence}
    assert evidence["carrier"] == Certainty.MEASURED
    if depth:
        assert evidence["sample-clock-line"] == Certainty.LIKELY
    assert (line.named.type, line.named.certainty) == (expected, certainty)


def test_harvest_clock_line(tmp_path: Path) -> None:
    rate, centre = 512_000, 320_000_000
    offset = -3 * rate // 10
    iq = clock_line(rate, 1.25, offset)
    write_scene(tmp_path, "line", iq, centre, rate)
    tune = f"{centre + offset + 100}:12000"
    args = ["harvest", "--data", str(tmp_path), "--retain"]
    assert main([*args, "--channel", f"{tune}:sample-clock", str(tmp_path)]) == 0
    with closing(sqlite3.connect(tmp_path / "harvest.db")) as db:
        ((protocol, fields),) = db.execute("SELECT protocol, fields FROM observations")
        assert protocol == "sample-clock-line"
        assert json.loads(fields)["facts"]["ripple"] == 250
        assert db.execute("SELECT count(*) FROM messages").fetchone() == (0,)


@pytest.mark.parametrize("fault", ["", "bare", "wrong period", "off grid", "keyed", "modulated"])
def test_both_clock_relationships_are_needed(fault: str) -> None:
    # A synthetic cut at a lower sample rate than the original recording.
    rate = 32_000
    samples = np.arange(2 * rate)
    frequency = 200 if fault != "off grid" else 240
    iq = clock_line(
        rate,
        2,
        frequency,
        period=34 if fault == "wrong period" else 32,
        depth=0 if fault == "bare" else 0.02,
    )
    if fault == "keyed":
        iq[rate : rate + rate // 10] = 0
    if fault == "modulated":
        iq *= np.exp(2j * np.sin(2 * np.pi * samples / 50))
    rng = np.random.default_rng(39)
    iq += 0.01 * (rng.normal(size=iq.size) + 1j * rng.normal(size=iq.size))
    spans = (Span(0, 2),)
    c = Candidate(0, 199_600, 209_600, 204_600, 17, 20, 1, spans)
    channel = Channel(c, rate, iq, spans, 0.0002)
    found = list(SampleClock().examine(channel, Context(0, 2_048_000, 2)))
    if fault:
        assert not found
    else:
        (line,) = found
        assert line.certainty == Certainty.LIKELY
        assert line.facts["ripple"] == 1000
