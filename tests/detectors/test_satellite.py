"""LRPT, Inmarsat-C, Iridium and 406 MHz beacons, on synthetic signals only."""

from __future__ import annotations

import numpy as np
import pytest

from airsweeper.catalogue import Observed
from airsweeper.detectors.base import Context, SliceSubject
from airsweeper.detectors.satellite import Aero
from airsweeper.model import Candidate, Certainty, Span
from airsweeper.survey import make_survey
from airsweeper.synth import generators, satellite
from airsweeper.synth.base import (
    IQ,
    Generator,
    fm,
    gfsk,
    random_bits,
    rrc_taps,
    shape,
    speech,
    tdma,
    unit,
)
from airsweeper.synth.scene import Placement
from tests.harness import analyse, assert_named, evidence
from tests.helpers import record

OWN = ("lrpt", "inmarsat-c", "iridium", "beacon-406")
RATE = 48_000.0


def _fm_voice(rng: np.random.Generator, seconds: float) -> IQ:
    return fm(3_000 * speech(rng, round(seconds * RATE), RATE), RATE)


def _am_voice(rng: np.random.Generator, seconds: float) -> IQ:
    return unit(1 + 0.8 * speech(rng, round(seconds * RATE), RATE).astype(complex))


def _carrier(rng: np.random.Generator, seconds: float) -> IQ:
    return np.ones(round(seconds * RATE), np.complex64)


PLAIN = (
    Generator("fm", RATE, 9_000.0, (0, 0), _fm_voice),
    Generator("am", RATE, 6_000.0, (0, 0), _am_voice),
    Generator("carrier", RATE, 200.0, (0, 0), _carrier),
)


def _surest(observations: tuple[Observed, ...]) -> Certainty:
    assert not [f.error for o in observations for f in o.findings if f.error]
    found = [f.evidence.certainty for o in observations for f in o.findings if f.evidence]
    return max(found, default=Certainty.UNKNOWN)


def _qpsk(rng: np.random.Generator, seconds: float, symbols: int) -> IQ:
    turns = rng.integers(0, 4, round(seconds * symbols) + 1)
    iq = shape(np.exp(0.5j * np.pi * turns), 8, rrc_taps(8, 0.4))
    return unit(iq[: round(seconds * symbols * 8)])


def _plain_qpsk(rng: np.random.Generator, seconds: float) -> IQ:
    return _qpsk(rng, seconds, 72_000)


def _bursts(rng: np.random.Generator, seconds: float) -> IQ:
    """Iridium's rate and frame, without its unique word."""
    return tdma(_qpsk(rng, seconds, 25_000), 200_000, 0.0083, 0.09)


def _msk(rng: np.random.Generator, seconds: float) -> IQ:
    """Squared, this has the same two lines as LRPT."""
    bits = random_bits(rng, round(seconds * 144_000) + 1)
    return gfsk(bits, 4, 576_000, 36_000, 0.5)[: round(seconds * 576_000)]


def _bpsk(rng: np.random.Generator, seconds: float) -> IQ:
    """Inmarsat-C's rate, without its unique word."""
    levels = random_bits(rng, round(seconds * 1_200) + 1) * 2.0 - 1.0
    iq = shape(levels, 40, rrc_taps(40, 0.6)).astype(complex)
    return unit(iq[: round(seconds * RATE)])


LOOKALIKES = {
    137_500_000: (
        Generator("qpsk", 576_000.0, 90_000.0, (0, 0), _plain_qpsk),
        Generator("msk", 576_000.0, 150_000.0, (0, 0), _msk),
    ),
    1_540_000_000: (Generator("bpsk", RATE, 1_600.0, (0, 0), _bpsk),),
    1_621_000_000: (Generator("bursts", 200_000.0, 30_000.0, (0, 0), _bursts),),
}


@pytest.mark.parametrize(
    ("type_id", "aim"),
    [
        ("lrpt", Certainty.MEASURED),
        ("inmarsat-c", Certainty.MEASURED),
        ("iridium", Certainty.MEASURED),
        ("beacon-406", Certainty.DECODED),
    ],
)
def test_each_type_is_named(type_id: str, aim: Certainty) -> None:
    rate = 600_000 if type_id == "inmarsat-c" else 2_400_000
    assert_named(type_id, aim, detectors=OWN, rate_hz=rate)


def test_sgb_sweep_only_reports_test_flag() -> None:
    from tests.test_listen_sgb import waveform, word

    def make(rng: np.random.Generator, seconds: float) -> IQ:
        # Invented test message with all fourteen spare bits set.
        burst = waveform(word((1 << 62) - (1 << 48)))
        return np.pad(burst, (30000, round(seconds * 153600) - 183600))

    name = "beacon-406-sgb"
    generator = Generator(name, 153600, 60000, (406000000, 406100000), make)
    seen = analyse(
        [Placement(generator, 406050000, 25)],
        406300000,
        1.5,
        detectors=(name,),
        store_content_for=(name,),
    )
    found = [e for o in seen if (e := evidence(o, name))]
    assert found and all(
        e.certainty == Certainty.DECODED and not e.content and e.facts == {"self_test": True}
        for e in found
    )


@pytest.mark.parametrize("damage", [(24, 35, 101, 107, 143), (25,), (106, 108)])
def test_beacon_repairs_both_words(damage):
    from airsweeper.detectors.satellite import Beacon406

    iq = satellite.beacon(np.random.default_rng(3), 1)[4800:]
    for index in damage:
        at = 3840 + index * 60
        iq[at : at + 60] = np.roll(iq[at : at + 60], 30)
    hit = Beacon406().burst(iq, 24000)
    assert hit and hit[0] == Certainty.DECODED
    np.testing.assert_array_equal(hit[3], satellite.beacon_message(True))


def test_inmarsat_recovery_eligibility() -> None:
    from airsweeper.detectors.satellite import InmarsatC

    detector = InmarsatC()
    assert detector.recovers(9.0, 1_542_000_000, 40_000, 2_400_000)
    assert not detector.recovers(8.0, 1_542_000_000, 40_000, 48_000)
    assert not detector.recovers(9.0, 1_500_000_000, 40_000, 48_000)
    assert not detector.recovers(9.0, 1_542_000_000, 40_000, 2_400_001)
    assert not detector.recovers(9.0, 1_542_000_000, 40_000, 60_000_000)


def test_the_faster_weather_signal_is_told_apart() -> None:
    place = Placement(satellite.LRPT_80K, 137_900_000, 20.0)
    seen = analyse([place], 137_700_000, 1.0, detectors=OWN)
    rates = [f.evidence.facts["rate"] for o in seen for f in o.findings if f.evidence]
    assert rates == [80_000]


def test_a_beacon_shows_its_kind_and_nothing_that_identifies_it() -> None:
    place = Placement(satellite.BEACON_SHORT, 406_040_000, 20.0)
    seen = analyse([place], 406_300_000, 1.0, detectors=OWN, store_content_for=OWN)
    found = max((e for o in seen if (e := evidence(o, "beacon-406"))), key=lambda e: e.certainty)
    assert found.certainty == Certainty.DECODED
    assert found.facts == {"message": "short", "self_test": True, "bursts": 1, "carries": "data"}
    assert not found.content


@pytest.mark.parametrize("centre", [137_500_000, 406_050_000, 1_540_000_000, 1_621_000_000])
def test_noise_gives_nothing(centre: int) -> None:
    assert _surest(analyse([], centre, 1.0, detectors=OWN)) == Certainty.UNKNOWN


@pytest.mark.parametrize("centre", LOOKALIKES)
def test_lookalikes_and_other_families_give_nothing(centre: int) -> None:
    every = generators()
    narrow = [every["cw"], every["rtty"], every["sstv"], *PLAIN]
    places = [Placement(g, centre - 240_000 + 40_000 * i, 20.0) for i, g in enumerate(narrow)]
    places += [Placement(g, centre + 110_000, 20.0) for g in LOOKALIKES[centre][:1]]
    places += [Placement(g, centre + 330_000, 20.0) for g in LOOKALIKES[centre][1:]]
    slow = centre == 1_540_000_000  # only narrow signals here, but they need longer
    if not slow:
        places.append(Placement(every["radio-mic"], centre - 420_000, 20.0))
        places.append(Placement(every["wfm"], centre + 620_000, 20.0))
    seen = analyse(
        places,
        centre,
        4.5 if slow else 1.0,
        detectors=OWN,
        rate_hz=600_000 if slow else 2_400_000,
    )
    # cw and the carrier are too narrow to be found in so short a time
    assert len(seen) >= len(places) - 2
    assert _surest(seen) < Certainty.MEASURED


def test_voice_in_the_beacon_band_is_not_a_beacon() -> None:
    placed = [Placement(g, 406_020_000 + 25_000 * i, 20.0) for i, g in enumerate(PLAIN)]
    seen = analyse(placed, 406_300_000, 2.0, detectors=OWN)
    assert len(seen) >= 3
    assert _surest(seen) < Certainty.MEASURED


@pytest.mark.parametrize(
    "type_id",
    [
        "inmarsat-aero-600",
        "inmarsat-aero-1200",
        "inmarsat-aero-10500",
        "inmarsat-aero-8400",
    ],
)
def test_aero_rates_are_named_by_rate(type_id: str) -> None:
    assert_named(type_id, Certainty.MEASURED, detectors=("aero",), rate_hz=600_000)


def test_aero_detector_does_not_name_other_carriers_or_noise() -> None:
    every = generators()
    places = [
        Placement(every["inmarsat-c"], 1_540_000_000, 20.0),
        Placement(every["iridium"], 1_540_000_000, 20.0),
    ]
    seen = analyse(places, 1_540_000_000, 4.5, detectors=("aero",), rate_hz=600_000)
    assert not [e for o in seen if (e := evidence(o, "inmarsat-aero-1200"))]
    assert not [e for o in seen if (e := evidence(o, "inmarsat-aero-600"))]
    assert not [e for o in seen if (e := evidence(o, "inmarsat-aero-10500"))]
    assert not [e for o in seen if (e := evidence(o, "inmarsat-aero-8400"))]


def test_aero_keeps_distinct_narrow_channels_five_khz_apart(tmp_path) -> None:
    centre, rate = 1_540_000_000, 600_000
    generator = generators()["inmarsat-aero-1200"]
    first, second = centre - 2_500, centre + 2_500
    placed = [Placement(generator, first, 20.0), Placement(generator, second, 20.0)]
    _, reader = record(tmp_path, placed, 3.0, centre_hz=centre, rate_hz=rate)
    span = (Span(0.0, 3.0),)
    with reader:
        survey = make_survey(reader)
        candidates = tuple(
            Candidate(-1, hz - 1_250, hz + 1_250, hz, 20.0, 0.0, 1.0, span)
            for hz in (first, first + 1_000, second)
        )
        subject = SliceSubject(survey, candidates, reader)
        found = list(Aero().examine(subject, Context(centre, rate, 3.0)))
    assert [(e.type, e.candidate.centre_hz) for e in found if e.candidate] == [
        ("inmarsat-aero-1200", first),
        ("inmarsat-aero-1200", second),
    ]


def test_aero_chunked_tune_matches_single_shot_across_chunk_boundaries(monkeypatch) -> None:
    from scipy import signal

    rate = 600_000
    target = 50_000
    centre = 1_540_000_000
    offset_hz = 113_750.0
    rng = np.random.default_rng(7)
    base = satellite.aero_10500(rng, 0.5)
    # Upsample to 600 kS/s and mix off-centre so multiple chunks are exercised.
    up = signal.resample_poly(base, rate // 2_000, 42_000 // 2_000).astype(np.complex64)
    n = np.arange(up.size, dtype=np.float64)
    shifted = (up * np.exp(2j * np.pi * (offset_hz / rate) * n)).astype(np.complex64)

    # Single-shot reference.
    turns = (offset_hz / rate) * n
    turns -= np.floor(turns)
    ref = shifted * np.exp(-2j * np.pi * turns).astype(np.complex64)
    taps = signal.firwin(255, 11_000, fs=rate).astype(np.float32)
    ref = signal.oaconvolve(ref, taps, mode="same")
    ref = signal.resample_poly(ref, 1, rate // target).astype(np.complex64)

    # Force small chunks so dozens of chunk boundaries fall inside the burst.
    monkeypatch.setattr(Aero, "CHUNK_SAMPLES", 4_096)
    chunked = Aero._tune(shifted, rate, centre, centre + offset_hz, 22_000, target)
    assert chunked.shape == ref.shape
    np.testing.assert_allclose(chunked, ref, atol=1e-4, rtol=1e-4)
    score, count = Aero._detect(chunked, target, 10_500)
    assert score > 0.78 and count >= 1


def test_aero_examine_streams_wide_input_in_bounded_chunks(tmp_path, monkeypatch) -> None:
    centre, rate, seconds = 1_540_000_000, 600_000, 2.0
    offset_hz = 120_000
    generator = generators()["inmarsat-aero-10500"]
    placed = [Placement(generator, centre + offset_hz, 20.0)]
    _, reader = record(tmp_path, placed, seconds, centre_hz=centre, rate_hz=rate)
    reads: list[int] = []
    real_read = reader.read

    def spy_read(start: int, count: int):
        reads.append(count)
        return real_read(start, count)

    monkeypatch.setattr(Aero, "BANK_CHUNK_SAMPLES", 65_536)
    with reader:
        survey = make_survey(reader)
        monkeypatch.setattr(reader, "read", spy_read)
        candidate = Candidate(
            -1,
            centre + offset_hz - 7_500,
            centre + offset_hz + 7_500,
            centre + offset_hz,
            20.0,
            0.0,
            1.0,
            (Span(0.0, seconds),),
        )
        subject = SliceSubject(survey, (candidate,), reader)
        found = list(Aero().examine(subject, Context(centre, rate, seconds)))
    assert reads and max(reads) <= 65_536
    assert [(e.type, e.candidate.centre_hz) for e in found if e.candidate] == [
        ("inmarsat-aero-10500", centre + offset_hz),
    ]
