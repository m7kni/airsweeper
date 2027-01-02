"""Public O-QPSK synchronisation only. All signals are invented."""

from pathlib import Path
from tempfile import TemporaryDirectory

import numpy as np
import pytest

from airsweeper.catalogue import Observed
from airsweeper.examine import Examiner
from airsweeper.model import Certainty
from airsweeper.sigmf import Reader
from airsweeper.synth import generators
from airsweeper.synth.scene import Placement, mix, write_scene
from airsweeper.taxonomy import load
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


@pytest.mark.parametrize("rate_hz", [2_400_000, 6_000_000, 10_000_000])
def test_ieee802154_burst_fragments(rate_hz: int) -> None:
    hz = 2_430_000_000
    wave = generators()["ieee802154"]
    seen = analyse(
        [Placement(wave, hz, 15)],
        hz,
        0.5,
        rate_hz=rate_hz,
        detectors=["ieee802154", "pulsed-comb"],
    )
    visible = [o for o in seen if not o.inside]
    (channel,) = [o for o in visible if o.named.type == "ieee802154"]
    assert channel.candidate.centre_hz == hz
    assert channel.named.certainty == Certainty.MEASURED
    fragments = [
        o
        for o in visible
        if o.named.type == "comb-pulsed"
        or (
            o.named.type is None
            and o.candidate.snr_db > 0
            and hz - 1_250_000 <= o.candidate.low_hz <= o.candidate.high_hz <= hz + 1_250_000
        )
    ]
    assert not fragments, "IEEE 802.15.4 fragments or pulsed comb still listed"


@pytest.mark.parametrize("offset", [710_000, 320_000], ids=["gap-only", "mixed-spans"])
def test_ieee802154_burst_fragments_leave_quiet_gap_signal_visible(offset: int) -> None:
    hz = 2_430_000_000
    tone_hz = hz + offset
    waves = generators()
    seen = analyse(
        [
            Placement(waves["ieee802154"], hz, 15, 0.0, 0.18),
            Placement(waves["ieee802154"], hz, 15, 0.67, 0.22),
            Placement(waves["carrier"], tone_hz, 34, 0.24, 0.36),
        ],
        hz,
        0.9,
        rate_hz=6_000_000,
        detectors=["ieee802154", "pulsed-comb"],
    )
    (channel,) = [o for o in seen if not o.inside and o.named.type == "ieee802154"]
    spans = channel.candidate.spans
    assert any(s.stop <= 0.18 for s in spans)
    assert any(s.start >= 0.67 for s in spans)
    assert all(s.stop <= 0.24 or s.start >= 0.60 for s in spans)
    assert any(
        not o.inside
        and o.candidate.low_hz <= tone_hz <= o.candidate.high_hz
        and o.candidate.width_hz < 20_000
        and any(s.start < 0.58 and s.stop > 0.26 for s in o.candidate.spans)
        for o in seen
    ), "separate narrow signal in the quiet gap was hidden"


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


def _analyse_with_usable(
    placements: list[Placement],
    centre_hz: int,
    seconds: float,
    rate_hz: int,
    usable_hz: int,
    detectors: list[str] | None,
) -> tuple[tuple[Observed, ...], set[str]]:
    iq = mix(placements, centre_hz, rate_hz, seconds, np.random.default_rng(1))
    with TemporaryDirectory() as folder:
        meta = write_scene(Path(folder), "scene", iq, centre_hz, rate_hz, usable_hz=usable_hz)
        with Reader(Path(folder), meta) as reader:
            examiner = Examiner(reader, only=detectors, taxonomy=load().uncapped())
            run = examiner.run()
            return run.observations, set(examiner.errors)


@pytest.mark.parametrize("usable_hz", [1_600_000, 1_660_000], ids=["80-percent", "83-percent"])
def test_centred_channel_in_2msps_capture(usable_hz: int) -> None:
    hz = 2_430_000_000
    wave = generators()["ieee802154"]
    seen, errors = _analyse_with_usable(
        [Placement(wave, hz, 15)],
        hz,
        0.5,
        2_000_000,
        usable_hz,
        None,
    )
    assert not errors
    visible = [o for o in seen if not o.inside]
    assert not any(o.named.type in {"pulses", "comb-pulsed"} for o in visible), (
        "centred 802.15.4 channel misnamed as pulsed interference"
    )
    channels = [o for o in visible if o.named.type == "ieee802154"]
    assert channels, "centred 2.0 MS/s channel was not detected"
    (channel,) = channels
    assert channel.named.certainty == Certainty.MEASURED
    assert channel.candidate.centre_hz == hz


def test_edge_channels_follow_capture_bounds() -> None:
    centre = 2_430_025_000
    rate = 12_000_000
    wave = generators()["ieee802154"]
    seen, errors = _analyse_with_usable(
        [
            Placement(wave, 2_425_000_000, 15),
            Placement(wave, 2_430_000_000, 15),
            Placement(wave, 2_435_000_000, 15),
        ],
        centre,
        0.5,
        rate,
        rate,
        ["ieee802154"],
    )
    assert not errors, "edge channel escaped the capture bounds and broke the bank"
    channels = sorted(
        o.candidate.centre_hz for o in seen if not o.inside and o.named.type == "ieee802154"
    )
    assert channels == [2_430_000_000, 2_435_000_000]


def test_delayed_bursts_in_long_capture() -> None:
    hz = 2_430_000_000
    start = 2.4
    wave = generators()["ieee802154"]
    seen = analyse(
        [Placement(wave, hz, 15, start, 0.10)],
        hz,
        3.0,
        rate_hz=4_000_000,
        detectors=["ieee802154", "pulses", "pulsed-comb"],
    )
    visible = [o for o in seen if not o.inside]
    channels = [o for o in visible if o.named.type == "ieee802154"]
    assert channels, "delayed bursts were not attributed"
    (channel,) = channels
    spans = channel.candidate.spans
    assert spans and all(s.start >= start for s in spans)
    assert spans[-1].stop <= start + 0.10
    assert not any(
        o.named.type is None
        and o.candidate.low_hz < hz + 1_000_000
        and o.candidate.high_hz > hz - 1_000_000
        for o in visible
    ), "unknown fragments overlap the 802.15.4 channel"
