"""GSM, GSM-R, LTE and NR: named at 20 dB, and nothing else is."""

from __future__ import annotations

import tracemalloc

import numpy as np
import pytest

from airsweeper.detectors.cellular import find_tones
from airsweeper.model import Certainty
from airsweeper.synth import generators
from airsweeper.synth.base import IQ, Generator, fm, speech, unit
from airsweeper.synth.cellular import GSM_HZ, NR_HZ, gsm, nr
from airsweeper.synth.scene import Placement, mix
from tests.harness import analyse, assert_named, evidence

OWN = ["gsm", "cellular"]
CENTRE = 940_000_000


def analogue(kind: str) -> Generator:
    rate = 480_000 if kind == "broadcast" else 48_000

    def make(rng: np.random.Generator, seconds: float) -> IQ:
        count = round(seconds * rate)
        if kind == "carrier":
            return np.ones(count, np.complex64)
        audio = speech(rng, count, rate)
        if kind == "am":
            return unit(1 + 0.8 * audio + 0j)
        return fm(audio * (60_000 if kind == "broadcast" else 2500), rate)

    return Generator(kind, rate, 180_000 if kind == "broadcast" else 8000, (0, 0), make)


def found_types(placements: list[Placement], seed: int = 1) -> list[str]:
    found = analyse(placements, CENTRE, 1.0, seed, detectors=OWN)
    assert not [f.error for o in found for f in o.findings if f.error]
    return [f.evidence.type for o in found for f in o.findings if f.evidence]


@pytest.mark.parametrize("type_id", ["gsm", "gsm-r", "lte", "nr"])
@pytest.mark.parametrize("seed", [1, 3])
def test_named_at_20_db(type_id: str, seed: int) -> None:
    observed = assert_named(type_id, Certainty.MEASURED, seed=seed, detectors=OWN)
    assert observed.named.type == type_id


@pytest.mark.parametrize(("type_id", "period_ms"), [("lte", 5), ("nr", 20)])
def test_public_sync_timing(type_id: str, period_ms: int) -> None:
    found = evidence(assert_named(type_id, Certainty.MEASURED, detectors=OWN), type_id)
    assert found is not None
    assert found.certainty == Certainty.MEASURED
    assert set(found.facts) == {"spacing_hz", "prefix_ratio", "sync_ms", "sync_bursts"}
    assert found.facts["sync_ms"] == period_ms
    # Just under 224 ms of complete symbols, with an arbitrary starting phase.
    assert 220 // period_ms <= int(found.facts["sync_bursts"]) <= 225 // period_ms + 1


@pytest.mark.parametrize("type_id", ["gsm", "gsm-r"])
def test_public_sync_multiframe(type_id: str) -> None:
    found = evidence(assert_named(type_id, Certainty.MEASURED, detectors=OWN), type_id)
    assert found is not None
    # Four or five long gaps (frame 40 to the next frame 0) in a second.
    assert 4 <= int(found.facts["multiframe_boundaries"]) <= 5
    assert found.facts["sync_ms"] == 46.15
    assert found.facts["long_sync_ms"] == 50.77


@pytest.mark.parametrize("period_ms", [5, 10, 40])
def test_nr_reports_the_observed_interval_not_the_search_period(period_ms: int) -> None:
    signal = Generator(
        "nr", NR_HZ, 4_500_000, (0, 0), lambda rng, s: nr(rng, s, period_ms=period_ms)
    )
    found = analyse([Placement(signal, CENTRE, 20)], CENTRE, 0.35, 1, 6_000_000, OWN)
    assert [o.named.type for o in found if o.named.type] == ["nr"]
    (sync,) = [e for o in found if (e := evidence(o, "nr"))]
    assert sync.facts["sync_ms"] == period_ms
    assert 220 // period_ms <= int(sync.facts["sync_bursts"]) <= 225 // period_ms + 1


def test_one_nr_gap_is_not_a_measured_period() -> None:
    signal = Generator("nr", NR_HZ, 4_500_000, (0, 0), lambda rng, s: nr(rng, s, period_ms=80))
    found = analyse([Placement(signal, CENTRE, 20)], CENTRE, 0.35, 1, 6_000_000, OWN)
    (sync,) = [e for o in found if (e := evidence(o, "nr"))]
    assert sync.facts["sync_bursts"] == 2
    assert "sync_ms" not in sync.facts


def test_every_tone_is_followed_by_a_synchronisation_burst() -> None:
    found = evidence(assert_named("gsm", Certainty.MEASURED, detectors=OWN), "gsm")
    assert found is not None
    # five tones in each 235.4 ms, so 20 to 22 in a second
    assert 20 <= float(found.facts["tones"]) <= 22
    assert found.facts["sync_bursts"] == found.facts["tones"]


def test_wide_tone_search_workspace() -> None:
    rate = 2_400_000
    iq = mix([], CENTRE, rate, 4_000_000 / rate, np.random.default_rng(919))
    tracemalloc.start()
    try:
        tones = find_tones(iq, rate)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert tones is None
    # Scratch space should fit inside the size of the input, not several full spectrograms.
    assert peak < iq.nbytes, "tone search workspace exceeds input size"


def test_loud_beacon_survives_a_purer_quiet_line() -> None:
    rate = 2_400_000
    # The steady line has a higher power share in its own band than the beacon bursts,
    # but too little absolute power. Reject it before choosing the best line in each row.
    scene = [
        Placement(generators()["gsm"], CENTRE, 35),
        Placement(analogue("carrier"), CENTRE - 400_000, 35),
    ]
    iq = mix(scene, CENTRE, rate, 0.5, np.random.default_rng(919))
    tones = find_tones(iq, rate)
    assert tones is not None
    assert tones.hz == pytest.approx(67_708, abs=1000)
    assert 10 <= tones.times.size <= 11
    assert np.allclose(np.diff(tones.times), 0.04615, atol=0.005)


def test_only_tones_in_the_loud_half_of_a_beacon_count() -> None:
    iq = gsm(np.random.default_rng(123), 1)
    iq[: iq.size // 2] *= 0.01
    tones = find_tones(iq, GSM_HZ)
    assert tones is not None
    # Five frequency correction bursts per 235.4 ms, a quarter bit rate above centre.
    assert 10 <= tones.times.size <= 11
    assert np.all(tones.times >= 0.5)
    assert tones.hz == pytest.approx(67_708, abs=1000)
    assert tones.share > 0.6


@pytest.mark.parametrize("offset", [-4000, 4000])
def test_traffic_carrier_without_tones(offset: int) -> None:
    signal = Generator("gsm", GSM_HZ, 240_000, (0, 0), lambda rng, s: gsm(rng, s, beacon=False))
    found = analyse([Placement(signal, CENTRE + offset, 20)], CENTRE, 1.0, 2, detectors=OWN)
    kept = [e for o in found if (e := evidence(o, "gsm"))]
    assert len(kept) == 1
    assert "slots" in kept[0].facts
    assert "tones" not in kept[0].facts
    assert "multiframe_boundaries" not in kept[0].facts
    assert "long_sync_ms" not in kept[0].facts


def test_railway_band_ends_at_925_mhz() -> None:
    signal = generators()["gsm"]
    centre = 925_000_000
    placed = [Placement(signal, centre - 400_000, 20), Placement(signal, centre + 400_000, 20)]
    found = analyse(placed, centre, 1.0, detectors=OWN)
    kept = {o.named.type: o.candidate.centre_hz for o in found if evidence(o, o.named.type or "")}
    assert kept["gsm-r"] < centre < kept["gsm"]


def test_neighbours_in_a_wide_slice_keep_their_names_and_edges() -> None:
    fast = Generator("nr", 15_360_000, 8_640_000, (0, 0), lambda rng, s: nr(rng, s, 30_000))
    types = generators()
    lte = [Placement(types["lte"], CENTRE - 1_500_000, 20)]
    found = analyse(lte, CENTRE, 1.0, 1, 10_000_000, OWN)
    kept = [o for o in found if evidence(o, "lte")]
    assert len(kept) == 1
    assert kept[0].candidate.centre_hz == pytest.approx(CENTRE - 1_500_000, abs=30_000)
    assert kept[0].candidate.width_hz == pytest.approx(4_500_000, rel=0.03)
    found = analyse([Placement(fast, CENTRE, 20)], CENTRE, 1.0, 1, 10_000_000, OWN)
    kept_nr = [e for o in found if (e := evidence(o, "nr"))]
    assert len(kept_nr) == 1
    assert kept_nr[0].facts["spacing_hz"] == 30_000
    assert kept_nr[0].facts["sync_ms"] == 20


@pytest.mark.parametrize("seed", [1, 2, 3])
@pytest.mark.parametrize("rate", [6_000_000, 10_000_000])
@pytest.mark.parametrize("type_id", ["lte", "nr"])
def test_wide_signal_edges_belong_to_the_named_signal(type_id: str, rate: int, seed: int) -> None:
    signal = Placement(generators()[type_id], CENTRE, 15)
    found = analyse([signal], CENTRE, 0.5, seed, rate, OWN)
    visible = [o for o in found if not o.inside]
    assert [o.named.type for o in visible] == [type_id], "wide signal left separate edge strips"
    assert visible[0].named.certainty == Certainty.MEASURED
    assert visible[0].candidate.centre_hz == pytest.approx(CENTRE, abs=10_000)


@pytest.mark.parametrize(("type_id", "half_hz"), [("lte", 2_250_000), ("nr", 2_250_000)])
@pytest.mark.parametrize(("offset_hz", "snr_db"), [(-45_000, 21), (60_000, 28)])
@pytest.mark.parametrize("rate", [6_000_000, 10_000_000])
def test_wide_signal_edges_leave_a_narrow_neighbour(
    type_id: str, half_hz: int, offset_hz: int, snr_db: int, rate: int
) -> None:
    # A nearby carrier can raise the smoothed spectrum past the cellular band edge.
    neighbour = CENTRE + (half_hz + offset_hz if offset_hz > 0 else offset_hz - half_hz)
    scene = [
        Placement(generators()[type_id], CENTRE, 15),
        Placement(analogue("carrier"), neighbour, snr_db),
    ]
    found = analyse(scene, CENTRE, 1.35, 1, rate, [*OWN, "carrier"])
    visible = [o for o in found if not o.inside]
    assert sorted(o.named.type or "unknown" for o in visible) == sorted([type_id, "carrier"]), (
        "wide signal must absorb edge strips but keep the narrow neighbour"
    )
    (carrier,) = [o for o in visible if o.named.type == "carrier"]
    assert carrier.named.certainty == Certainty.MEASURED
    assert carrier.candidate.centre_hz == pytest.approx(neighbour, abs=2_000)


def test_without_a_synchronisation_signal_it_stays_ofdm() -> None:
    """At the edge of a carrier the prefix shows, but LTE and NR cannot be told apart."""
    lte = generators()["lte"]

    def shifted(rng: np.random.Generator, seconds: float) -> IQ:
        # moved here, not by the scene, which would fold the far side back into the slice
        iq = lte.make(rng, seconds)
        turn = np.exp(2j * np.pi * 1_800_000 / lte.rate_hz * np.arange(iq.size))
        return (iq * turn).astype(np.complex64)

    edge = Generator("lte", lte.rate_hz, lte.width_hz, (0, 0), shifted)
    assert found_types([Placement(edge, CENTRE, 20)]) == ["ofdm"]


def test_nothing_in_noise() -> None:
    assert found_types([]) == []


@pytest.mark.parametrize("kind", ["fm", "am", "carrier", "broadcast"])
def test_nothing_on_analogue_signals(kind: str) -> None:
    assert found_types([Placement(analogue(kind), CENTRE + 100_000, 40)]) == []


@pytest.mark.parametrize("type_id", ["dab", "dvb-t", "dvb-t2", "ofdm"])
def test_nothing_on_broadcast_ofdm(type_id: str) -> None:
    assert found_types([Placement(generators()[type_id], CENTRE, 20)]) == []
