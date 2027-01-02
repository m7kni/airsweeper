"""Invented LE advertising bursts through the recording reader and examiner."""

from __future__ import annotations

from dataclasses import replace
from functools import partial

import numpy as np
import pytest

from airsweeper.model import Certainty, Evidence
from airsweeper.synth import generators
from airsweeper.synth.base import Generator, gfsk, random_bits
from airsweeper.synth.ble_adv import make
from airsweeper.synth.scene import Placement
from airsweeper.trial import analyse
from tests.harness import assert_named, evidence


def test_named_by_the_full_examiner() -> None:
    observed = assert_named("ble-adv", Certainty.MEASURED)
    assert observed.named.certainty == Certainty.MEASURED
    assert not observed.named.disputed


def _hits(
    hz: int,
    *,
    prefix: bytes | None = None,
    offset: int = 0,
    deviation: int = 250_000,
) -> list[Evidence]:
    gen = generators()["ble-adv"]
    if prefix is not None:
        gen = replace(gen, make=partial(make, prefix=prefix, deviation_hz=deviation))
    scene = [Placement(gen, hz + offset, 24)] if hz else []
    observations = analyse(
        scene,
        (hz or 2_402_000_000) - 300_000,
        0.5,
        rate_hz=3_200_000,
        detectors=["ble-adv"],
        store_content_for=("ble-adv",),
    )
    assert not [f.error for o in observations for f in o.findings if f.error]
    return [hit for o in observations if (hit := evidence(o, "ble-adv"))]


@pytest.mark.parametrize(
    ("channel", "hz", "offset"),
    [(37, 2_402_000_000, -80_000), (38, 2_426_000_000, 0), (39, 2_480_000_000, 100_000)],
)
def test_primary_channels(channel: int, hz: int, offset: int) -> None:
    (hit,) = _hits(hz, offset=offset)
    assert hit.certainty == Certainty.MEASURED
    assert hit.facts == {"channel": channel}
    assert not hit.content
    assert hit.candidate and hit.candidate.centre_hz == hz
    assert all(0 < s.seconds < 0.0004 for s in hit.candidate.spans)


def test_adverse_controls() -> None:
    # Core 5.4, Vol 6, Part B §2.1, in transmission order.
    fixed = bytes.fromhex("aa d6 be 89 8e")
    hz = 2_402_000_000
    assert _hits(hz, prefix=fixed)
    assert not _hits(hz, prefix=bytes.fromhex("aa d6 be 88 8e"))
    assert not _hits(hz, prefix=bytes.fromhex("55 d6 be 89 8e"))
    assert not _hits(hz, prefix=fixed, deviation=75_000)
    assert not _hits(hz, offset=350_000)
    assert not _hits(hz, prefix=fixed + bytes(48))  # longer than a primary burst
    assert not _hits(2_404_000_000)
    assert not _hits(0)


def test_delayed_bursts_are_found() -> None:
    hz = 2_402_000_000
    start = 2.2
    seconds = 3.0
    observations = analyse(
        [Placement(generators()["ble-adv"], hz, 24, start, 0.7)],
        hz,
        seconds,
        rate_hz=3_200_000,
        detectors=["ble-adv"],
    )
    hits = [hit for o in observations if (hit := evidence(o, "ble-adv"))]
    assert hits, "delayed BLE advertising bursts were not found"
    (hit,) = hits
    assert hit.certainty == Certainty.MEASURED
    assert hit.facts == {"channel": 37}
    assert hit.candidate
    spans = hit.candidate.spans
    assert spans and all(s.start >= start for s in spans)
    assert spans[-1].stop <= seconds


def _even_bursts(rng: np.random.Generator, seconds: float) -> np.ndarray:
    rate = 4_000_000
    iq = np.zeros(round(rate * seconds), np.complex64)
    sync = np.unpackbits(np.frombuffer(b"\xaa\xd6\xbe\x89\x8e", np.uint8), bitorder="little")
    burst = gfsk(np.concatenate((sync, random_bits(rng, 56))), 4, rate, 250_000, 0.5)
    spacing = round(0.000504 * rate)
    for index in range(2001):
        start = 100 + index * spacing
        iq[start : start + burst.size] = burst[: iq.size - start]
    return iq


def test_duty_is_sparse_beyond_the_span_cap() -> None:
    hz = 2_402_000_000
    seconds = 1.02
    generator = Generator(
        "ble-adv-even", 4_000_000, 1_000_000, (hz, hz), _even_bursts, min_rate_hz=4_000_000
    )
    observations = analyse(
        [Placement(generator, hz, 24)],
        hz,
        seconds,
        rate_hz=2_000_000,
        detectors=["ble-adv"],
    )
    (hit,) = [hit for o in observations if (hit := evidence(o, "ble-adv"))]
    assert hit.candidate
    # 2,001 bursts of about 96 us over 1.02 s: sparse airtime, not the merged gaps.
    assert 0.10 < hit.candidate.duty < 0.30
    assert len(hit.candidate.spans) <= 2000
