"""Public O-QPSK synchronisation only. All signals are invented."""

import numpy as np
import pytest

from airsweeper.model import Certainty
from airsweeper.synth import generators
from airsweeper.synth.scene import Placement
from tests.harness import analyse, assert_named, evidence


def test_ieee802154_examiner() -> None:
    seen = assert_named("ieee802154", Certainty.MEASURED, detectors=["ieee802154"])
    hit = evidence(seen, "ieee802154")
    assert hit and hit.certainty == Certainty.MEASURED
    assert not hit.content
    assert hit.facts == {"channel": 11 + (seen.candidate.centre_hz - 2405000000) // 5000000}


@pytest.mark.parametrize(("hz", "channel"), [(2405000000, 11), (2480000000, 26)])
def test_raster_and_offset(hz: int, channel: int) -> None:
    wave = generators()["ieee802154"]
    seen = analyse(
        [Placement(wave, hz + 85000, 15)],
        hz - 550000,
        0.4,
        rate_hz=4800000,
        detectors=["ieee802154"],
    )
    (entry,) = [o for o in seen if o.named.type == "ieee802154"]
    assert entry.candidate.centre_hz == hz
    hit = evidence(entry, "ieee802154")
    assert hit and hit.facts == {"channel": channel}


def test_half_sine_chips() -> None:
    # IEEE 802.15.4-2006, Table 24, c0 first. At the pulse peaks the axes alternate.
    wave = generators()["ieee802154"]
    iq = wave.make(np.random.default_rng(12), 0.1)
    start = int(np.flatnonzero(abs(iq) > 0.99)[0])
    peaks = iq[start : start + 640 : 2]
    assert np.allclose(peaks[::2].imag, 0, atol=1e-6)
    assert np.allclose(peaks[1::2].real, 0, atol=1e-6)
    assert np.allclose(abs(iq[start : start + 639]), 1)
    chips = np.packbits(peaks.real + peaks.imag > 0).tobytes()
    assert chips == bytes.fromhex("d9c3522e" * 8 + "9c3522ed7b8c9607")


@pytest.mark.parametrize(
    "control", ["valid", "noise", "off-grid", "preamble", "reversed", "conjugate"]
)
def test_header_controls(control: str) -> None:
    from dataclasses import replace

    wave = generators()["ieee802154"]
    hz = 2410000000 if control != "off-grid" else 2412500000
    iq = wave.make(np.random.default_rng(2), 0.4)
    start = int(np.flatnonzero(abs(iq) > 0.99)[0])
    header = iq[start : start + 640].copy()
    if control == "preamble":
        header[512:] = header[:128]
    if control == "reversed":
        header[512:] = np.roll(header[512:], 64)
    if control == "conjugate":
        header = header.conj()
    iq.fill(0)
    # Straddle a 100 ms boundary with the only header in the recording.
    iq[399680:400320] = header
    placed = (
        [] if control == "noise" else [Placement(replace(wave, make=lambda rng, s: iq), hz, 25)]
    )
    seen = analyse(placed, hz, 0.4, rate_hz=4000000, detectors=["ieee802154"])
    assert not any(f.error for o in seen for f in o.findings)
    assert any(evidence(o, "ieee802154") for o in seen) == (control == "valid")
