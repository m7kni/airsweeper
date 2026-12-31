"""Interference is found, and is not seen where there is none."""

from __future__ import annotations

import numpy as np
import pytest

from airsweeper.model import Certainty
from airsweeper.synth import generators
from airsweeper.synth.base import Generator, unit
from airsweeper.synth.scene import Placement
from tests.harness import analyse, assert_named

OWN = ["steady-comb", "pulsed-comb", "pulses", "carrier"]


@pytest.mark.parametrize("rate", [2_400_000, 5_000_000])
@pytest.mark.parametrize("snr", [10, 20])
def test_whole_slice_pulses(rate: int, snr: int) -> None:
    """Repeated radio bursts have shoulders, unlike a whole-slice impulse."""
    from dataclasses import replace

    hz = 2_430_000_000
    waves = generators()
    # White noise at the recording rate, not upsampled narrow pulses.
    source = waves["pulses"]
    pulse = replace(
        source,
        rate_hz=rate,
        width_hz=0.8 * rate,
        make=lambda rng, seconds: source.make(rng, seconds * rate / source.rate_hz),
    )
    for wave, expected, seconds in [
        (pulse, "pulses", 2.0),
        (waves["ieee802154"], "ieee802154", 1.0),
    ]:
        found = analyse(
            [Placement(wave, hz, snr)],
            hz,
            seconds,
            rate_hz=rate,
            detectors=["ieee802154", "pulses"],
        )
        assert not any(f.error for o in found for f in o.findings)
        assert {o.named.type for o in found if o.named.certainty >= Certainty.MEASURED} == {
            expected
        }


@pytest.mark.parametrize("type_id", ["comb-steady", "comb-pulsed", "pulses", "carrier"])
@pytest.mark.parametrize("seed", [1, 2])
def test_named(type_id: str, seed: int) -> None:
    assert_named(type_id, Certainty.MEASURED, seed=seed, detectors=OWN)


def test_comb_lists_its_teeth_once() -> None:
    comb = Placement(generators()["comb-steady"], 433_920_000, 22.0)
    found = analyse([comb], 433_920_000, 2.0, detectors=OWN)
    combs = [o for o in found if o.named.type == "comb-steady"]
    assert len(combs) == 1
    assert len(combs[0].candidate.teeth) >= 18


def test_channels_on_a_raster_are_not_a_comb() -> None:
    carrier = generators()["carrier"]
    placed = [Placement(carrier, 169_400_000 + n * 50_000, 20.0) for n in range(12)]
    found = analyse(placed, 169_675_000, 2.0, detectors=OWN)
    assert {o.named.type for o in found} == {"carrier"}


def test_scattered_carriers_are_not_a_comb() -> None:
    carrier = generators()["carrier"]
    places = np.random.default_rng(5).uniform(-900_000, 900_000, 25)
    placed = [Placement(carrier, 433_000_000 + round(p), 20.0) for p in places]
    found = analyse(placed, 433_000_000, 2.0, detectors=OWN)
    assert not any(o.candidate.teeth for o in found)


@pytest.mark.parametrize("direction", [-1, 1])
def test_a_single_weaker_neighbour_does_not_modulate_a_carrier(direction: int) -> None:
    def make(rng: np.random.Generator, seconds: float) -> np.ndarray:
        t = np.arange(round(seconds * 48_000)) / 48_000
        return unit((1 + 0.07 * np.exp(direction * 2j * np.pi * 480 * t)).astype(np.complex64))

    pair = Generator("pair", 48_000, 1000, (0, 0), make)
    found = analyse(
        [Placement(pair, 60_100_000, 25)], 60_000_000, 3, rate_hz=500_000, detectors=["carrier"]
    )
    assert [o.named.type for o in found] == ["carrier"]


@pytest.mark.parametrize("kind", ["pilot", "keyed", "data"])
def test_a_weaker_neighbour_cannot_hide_modulation(kind: str) -> None:
    def make(rng: np.random.Generator, seconds: float) -> np.ndarray:
        t = np.arange(round(seconds * 48_000)) / 48_000
        main = 1 + 0.06 * np.cos(2 * np.pi * 180 * t)
        if kind == "keyed":
            main = (t % 0.3 < 0.2).astype(float)
        if kind == "data":
            main = np.exp(0.6j * rng.choice([-1, 1], size=t.size // 240).repeat(240))
        return unit((main + 0.09 * np.exp(2j * np.pi * 480 * t)).astype(np.complex64))

    wave = Generator("modulated", 48_000, 1000, (0, 0), make)
    found = analyse(
        [Placement(wave, 60_100_000, 25)], 60_000_000, 3, rate_hz=500_000, detectors=["carrier"]
    )
    assert found and all(o.named.type != "carrier" for o in found)


def test_independently_drifting_lines_are_one_local_source() -> None:
    row = assert_named(
        "local-spurs", Certainty.MEASURED, detectors=["steady-comb"], rate_hz=100_000
    )
    assert len(row.candidate.teeth) == 3


def lines_beside_spurs(offsets: tuple[int, ...], rate: int) -> list[tuple[str, int]]:
    """Weak local spurs 100 kHz up, with stronger unrelated carriers at the offsets."""
    waves = generators()
    centre = 60_000_000
    placed = [Placement(waves["local-spurs"], centre + 100_000, 15)]
    placed.extend(Placement(waves["carrier"], centre + hz, 36) for hz in offsets)
    found = analyse(placed, centre, 4, rate_hz=rate, detectors=["steady-comb", "carrier"])
    return sorted((str(o.named.type), len(o.candidate.teeth)) for o in found)


SCATTERED = (-347_000, -304_000, -201_000, -167_000, -121_000, 207_000, 268_000, 329_000)
GROUP = (-75_000, -61_000, -46_500)


@pytest.mark.parametrize("offsets", [SCATTERED[:1], SCATTERED, GROUP], ids=["one", "busy", "group"])
def test_local_spurs_beside_stronger_carriers(offsets: tuple[int, ...]) -> None:
    carriers = [("carrier", 0)] * len(offsets)
    assert lines_beside_spurs(offsets, 1_000_000) == [*carriers, ("local-spurs", 3)]


@pytest.mark.parametrize("rate", [3_000_000, 10_000_000])
def test_local_spurs_in_wider_recordings(rate: int) -> None:
    row = assert_named(
        "local-spurs", Certainty.MEASURED, 15, seed=200, detectors=["steady-comb"], rate_hz=rate
    )
    assert len(row.candidate.teeth) == 3


@pytest.mark.parametrize("target", ["local-spurs", "cw"])
def test_wide_spurs_beside_stronger_group(target: str) -> None:
    waves = generators()
    centre = 121_000_000
    placed = [
        Placement(waves["carrier"], centre + hz, snr)
        for hz, snr in [(46_000, 36), (60_000, 40), (73_000, 36)]
    ]
    hz = centre + 100_000
    if target == "local-spurs":
        placed.append(Placement(waves[target], hz, 15))
    else:
        # A keyed transmission between two drifting tones must not be counted as a spur.
        placed.extend(
            [
                Placement(waves[target], hz, 29),
                Placement(waves["carrier"], hz - 12_500, 15, drift_hz=-10),
                Placement(waves["carrier"], hz + 11_750, 15, drift_hz=9),
            ]
        )
    found = analyse(
        placed, centre, 5, rate_hz=3_000_000, detectors=["steady-comb", "carrier", "cw"]
    )
    assert not any(f.error for o in found for f in o.findings)
    named = [o for o in found if o.named.type == target and o.named.certainty >= Certainty.MEASURED]
    summary = [o.named.type for o in found]
    if target == "local-spurs":
        assert named, f"weaker spur group was not named: {summary}"
        assert len(summary) == 4 and summary.count("carrier") == 3
    else:
        assert "local-spurs" not in summary
    (signal,) = named
    assert signal.candidate.low_hz <= hz <= signal.candidate.high_hz
    if target == "local-spurs":
        assert len(signal.candidate.teeth) == 3


@pytest.mark.parametrize("rate", [1_000_000, 4_000_000])
def test_a_close_group_of_plain_carriers_is_not_local_spurs(rate: int) -> None:
    centre = 60_000_000
    placed = [Placement(generators()["carrier"], centre + hz, 20) for hz in (*SCATTERED, *GROUP)]
    found = analyse(placed, centre, 4, rate_hz=rate, detectors=["steady-comb", "carrier"])
    assert [o.named.type for o in found] == ["carrier"] * len(placed)


@pytest.mark.parametrize(("hum", "pilot"), [(True, False), (False, False), (True, True)])
def test_fixed_lines_need_mains_sidebands_without_a_pilot(hum: bool, pilot: bool) -> None:
    def make(rng: np.random.Generator, seconds: float) -> np.ndarray:
        t = np.arange(round(seconds * 48_000)) / 48_000
        envelope = 2 + hum * (0.1 * np.cos(2 * np.pi * 50 * t) + 0.06 * np.cos(2 * np.pi * 100 * t))
        if pilot:
            envelope += 0.6 * np.cos(2 * np.pi * 73 * t)
        return unit(
            (envelope + np.exp(2j * np.pi * 7300 * t) + np.exp(-2j * np.pi * 9100 * t)).astype(
                np.complex64
            )
        )

    lines = Generator("lines", 48_000, 20_000, (0, 0), make)
    found = analyse(
        [Placement(lines, 60_005_000, 15)],
        60_000_000,
        4,
        rate_hz=100_000,
        detectors=["steady-comb"],
    )
    assert len(found) == (1 if hum and not pilot else 3)
    assert any(o.named.type == "local-spurs" for o in found) == (hum and not pilot)


def test_a_comb_with_weak_continuous_teeth() -> None:
    centre = 60_000_000
    lines = [
        Placement(generators()["carrier"], centre + 3200 + n * 31_321, 15 if n % 4 == 0 else -2)
        for n in range(-6, 7)
    ]
    found = analyse(lines, centre, 4, rate_hz=600_000, detectors=["steady-comb"])
    (comb,) = [o for o in found if o.named.type == "comb-steady"]
    assert len(comb.candidate.teeth) >= 10


def test_a_tone_on_a_carrier_is_not_a_bare_carrier() -> None:
    def make(rng: np.random.Generator, seconds: float) -> np.ndarray:
        t = np.arange(round(seconds * 48_000)) / 48_000
        return unit((1 + 0.2 * np.sin(2 * np.pi * 90 * t)).astype(np.complex64))

    tone = Generator("am", 48_000, 1000, (0, 0), make)
    # where no band plan suggests a name
    found = analyse([Placement(tone, 60_100_000, 20.0)], 60_000_000, 2.0, detectors=OWN)
    assert [o.named.type for o in found] == [None]


def test_a_transmitter_on_for_two_seconds_with_nothing_said_is_a_carrier() -> None:
    carrier = generators()["carrier"]
    placed = [Placement(carrier, 433_200_000, 20.0, start_s=2.0, seconds=2.0)]
    found = analyse(placed, 433_000_000, 6.0, detectors=["carrier"])
    assert [o.named.type for o in found] == ["carrier"]


@pytest.mark.parametrize("seed", [1, 3])
def test_ethernet_needs_the_idle_spectrum(seed: int) -> None:
    from dataclasses import replace
    from functools import partial

    from airsweeper.synth.interference import ethernet

    wave = generators()["ethernet-100tx"]
    wrong = replace(wave, make=partial(ethernet, shuffled=True))
    for signal in (wave, wrong, None):
        places = [Placement(signal, 150_008_450, 12)] if signal else []
        found = analyse(
            places, 150_000_000, 0.5, seed, rate_hz=4_800_000, detectors=["steady-comb"]
        )
        hits = [o for o in found if o.named.type == "ethernet-100tx"]
        if signal is wave:
            (observed,) = hits
            assert observed.named.certainty == Certainty.MEASURED
            assert len(observed.candidate.teeth) > 50
            evidence = observed.findings[0].evidence
            assert evidence and not evidence.content
            assert float(evidence.facts["correlation"]) > 0.75
            assert evidence.facts["spacing"] == pytest.approx(61_065, abs=1)
        else:
            assert not hits
            if signal is wrong:
                assert any(o.named.type == "comb-steady" for o in found)


@pytest.mark.parametrize("line", [9805, 9803])
def test_dmr_beacon_on_an_idle_ethernet_line(line: int) -> None:
    from dataclasses import replace
    from functools import partial

    from airsweeper.synth.fourfsk import dmr_beacon
    from airsweeper.synth.interference import ethernet

    waves = generators()
    idle = replace(waves["ethernet-100tx"], make=partial(ethernet, centre_line=line))
    beacon = replace(waves["dmr"], make=dmr_beacon)
    hz = 150_143_000
    found = analyse(
        [Placement(idle, hz, 4), Placement(beacon, hz, 42)],
        150_000_000,
        0.5,
        rate_hz=4_800_000,
        detectors=["steady-comb", "fourfsk"],
    )
    (comb,) = [o for o in found if o.named.type == "ethernet-100tx"]
    assert len(comb.candidate.teeth) > 50
    (signal,) = [o for o in found if o.named.type == "dmr"]
    assert signal.named.certainty == Certainty.MEASURED and not signal.inside
    assert signal.candidate.low_hz <= hz <= signal.candidate.high_hz
    # On the faint harmonic only the burst is visible. On the strong
    # harmonic the same candidate also contains a genuine steady line.
    assert (signal.candidate.centre_hz in comb.candidate.teeth) == (line == 9803)


def test_keyed_packet_on_a_steady_comb_tooth() -> None:
    hz = 150_143_000
    waves = generators()
    found = analyse(
        [
            Placement(waves["comb-steady"], hz, 20),
            Placement(waves["ook-device"], hz, 24, seconds=0.29),
        ],
        150_000_000,
        1.0,
        detectors=["steady-comb", "srd"],
    )
    (comb,) = [o for o in found if o.named.type == "comb-steady"]
    (signal,) = [o for o in found if o.named.type == "ook-device"]
    assert signal.named.certainty == Certainty.MEASURED and not signal.inside
    assert signal.candidate.centre_hz in comb.candidate.teeth


@pytest.mark.parametrize("seconds", [0.0, 0.01])
def test_truncated_beacon_and_comb(seconds: float) -> None:
    from airsweeper.synth.fourfsk import dmr_beacon
    from airsweeper.synth.interference import ethernet

    rng = np.random.default_rng(1)
    assert ethernet(rng, seconds).size == round(seconds * 4_800_000)
    assert dmr_beacon(rng, seconds).size == round(seconds * 48_000)


LOCAL = ["envelope-timing", "drifting-harmonics"]


@pytest.mark.parametrize("name", ["drifting-harmonics", "mains-pulses", "display-timing"])
def test_local_timing_does_not_hide_a_beacon(name: str) -> None:
    from dataclasses import replace

    from airsweeper.synth.fourfsk import dmr_beacon

    waves = generators()
    hz, centre, radio = (
        (40_200_000, 40_125_000, 40_000_000)
        if name == "drifting-harmonics"
        else (150_143_000, 150_000_000, 150_143_000)
    )
    beacon = replace(waves["dmr"], make=dmr_beacon)
    found = analyse(
        [Placement(waves[name], hz, 12), Placement(beacon, radio, 42)],
        centre,
        1,
        rate_hz=1_200_000,
        detectors=[*LOCAL, "fourfsk"],
    )
    (pattern,) = [o for o in found if o.named.type == name]
    (signal,) = [o for o in found if o.named.type == "dmr"]
    assert signal.named.certainty == pattern.named.certainty == Certainty.MEASURED
    assert not signal.inside and not pattern.inside
    assert signal.candidate.low_hz <= radio <= signal.candidate.high_hz
    assert signal.candidate.centre_hz in pattern.candidate.teeth
    evidence = pattern.findings[0].evidence
    assert evidence
    if name == "drifting-harmonics":
        assert evidence.facts["fundamental"] == pytest.approx(400_000, abs=50)
        assert -3.6e6 < float(evidence.facts["slope"]) < -2.4e6
    elif name == "mains-pulses":
        assert evidence.facts["rate"] == pytest.approx(50, abs=0.15)
    else:
        assert evidence.facts["rate"] == pytest.approx(60, abs=0.15)
        assert evidence.facts["line_rate"] == pytest.approx(67_500, abs=5)


@pytest.mark.parametrize(("rate", "line"), [(60, 0), (50, 56_250), (59.94, 67_432.5)])
def test_other_envelope_rates(rate: float, line: float) -> None:
    from dataclasses import replace
    from functools import partial

    from airsweeper.synth.interference import display, mains

    name = "display-timing" if line else "mains-pulses"
    make = partial(display, frame_hz=rate, line_hz=line) if line else partial(mains, rate=rate)
    wave = replace(generators()[name], make=make)
    found = analyse(
        [Placement(wave, 150_143_000, 16)], 150_000_000, 1, rate_hz=1_200_000, detectors=LOCAL
    )
    (pattern,) = [o for o in found if o.named.type == name]
    evidence = pattern.findings[0].evidence
    assert evidence and evidence.facts["rate"] == pytest.approx(rate, abs=0.15)
    if line:
        assert evidence.facts["line_rate"] == pytest.approx(line, abs=5)


def test_three_sweeps_make_one_row() -> None:
    from dataclasses import replace
    from functools import partial

    from airsweeper.synth.interference import harmonics

    wave = replace(generators()["drifting-harmonics"], make=partial(harmonics, count=3))
    found = analyse(
        [Placement(wave, 40_400_000, 24)], 40_350_000, 1, rate_hz=1_200_000, detectors=LOCAL
    )
    (pattern,) = [o for o in found if o.named.type == "drifting-harmonics"]
    assert len(pattern.candidate.teeth) == 3


@pytest.mark.parametrize("fault", ["single", "flat", "opposite", "slower", "unrelated", "late"])
def test_sweeps_need_one_common_clock(fault: str) -> None:
    from dataclasses import replace
    from functools import partial

    from airsweeper.synth.interference import harmonics

    wave = replace(generators()["drifting-harmonics"], make=partial(harmonics, fault=fault))
    found = analyse(
        [Placement(wave, 40_200_000, 20)], 40_125_000, 1, rate_hz=1_200_000, detectors=LOCAL
    )
    assert found
    assert not any(o.findings for o in found)


def test_no_timing_on_hum_wrong_clocks_or_noise() -> None:
    from dataclasses import replace
    from functools import partial

    from airsweeper.synth.interference import display, mains

    waves = generators()
    wrong = [
        replace(waves["mains-pulses"], make=partial(mains, rate=62.5)),
        replace(waves["mains-pulses"], make=partial(mains, smooth=True)),
        replace(waves["display-timing"], make=partial(display, line_hz=64_100)),
        replace(waves["display-timing"], make=partial(display, frame_hz=57)),
        None,
    ]
    for wave in wrong:
        places = [Placement(wave, 150_143_000, 20)] if wave else []
        found = analyse(places, 150_000_000, 1, rate_hz=1_200_000, detectors=LOCAL)
        assert not any(o.findings for o in found)


@pytest.mark.parametrize(
    "name", ["display-timing", "mains-pulses", "drifting-harmonics", "ethernet-100tx"]
)
@pytest.mark.parametrize("when", ["late", "early", "middle"])
def test_local_source_during_part_of_a_recording(name: str, when: str) -> None:
    hz, centre, rate, total = 150_073_000, 150_000_000, 400_000, 5.1
    if name == "drifting-harmonics":
        hz, centre, rate, total = 40_200_000, 40_125_000, 1_200_000, 1.7
    if name == "ethernet-100tx":
        hz, centre, rate, total = 150_008_450, 150_000_000, 4_800_000, 1.7
    length = 0.45 if when == "middle" else 0.8
    start = {"early": 0, "late": total - length, "middle": (total - length) / 2}[when]
    signal = Placement(generators()[name], hz, 17, start, length)
    found = analyse([signal], centre, total, rate_hz=rate, detectors=[*LOCAL, "steady-comb"])
    (pattern,) = [o for o in found if o.named.type == name]
    assert pattern.named.certainty == Certainty.MEASURED
    assert any(s.start < start + length and s.stop > start for s in pattern.candidate.spans)


def test_matching_clocks_at_different_times_are_not_one_display() -> None:
    from dataclasses import replace
    from functools import partial

    from airsweeper.synth.interference import mains

    tone = replace(generators()["mains-pulses"], make=partial(mains, rate=60, smooth=True))
    found = analyse(
        [Placement(tone, 150_030_000, 18, 0, 0.6), Placement(tone, 150_097_500, 18, 0.8, 0.6)],
        150_000_000,
        1.5,
        rate_hz=400_000,
        detectors=LOCAL,
    )
    assert len(found) >= 2
    assert not any(o.findings for o in found)


@pytest.mark.parametrize(
    ("country", "pulse_hz", "expected"),
    [("uk", 60, set()), ("uk", 50, {"mains-pulses"}), ("generic", 60, {"mains-pulses"})],
)
def test_mains_rate_by_country(tmp_path, country, pulse_hz, expected):
    from dataclasses import replace
    from functools import partial

    from airsweeper.examine import Examiner
    from airsweeper.sigmf import Reader
    from airsweeper.synth.interference import mains
    from airsweeper.synth.scene import mix, write_scene

    wave = replace(generators()["mains-pulses"], make=partial(mains, rate=pulse_hz))
    iq = mix(
        [Placement(wave, 150_143_000, 16)], 150_000_000, 1_200_000, 1, np.random.default_rng(1)
    )
    meta = write_scene(tmp_path, "scene", iq, 150_000_000, 1_200_000)
    with Reader(tmp_path, meta) as reader:
        found = Examiner(reader, country=country, only=["envelope-timing"]).run()
    assert {o.named.type for o in found.observations if o.named.type} == expected


def test_narrow_display_needs_both_lines_and_a_matching_frame_rate(tmp_path):
    from airsweeper.examine import Examiner
    from airsweeper.sigmf import Reader
    from airsweeper.synth.scene import write_scene

    rate = 100_000
    t = np.arange(2 * rate) / rate
    rng = np.random.default_rng(42)
    noise = 0.02 * (rng.normal(size=t.size) + 1j * rng.normal(size=t.size))
    for spacing, expected in [(45_000, {"display-timing"}), (43_000, set())]:
        lines = np.cos(np.pi * spacing * t)
        iq = noise + lines * (1 + 0.7 * np.cos(2 * np.pi * 60 * t))
        meta = write_scene(tmp_path, str(spacing), iq.astype("c8"), 150_000_000, rate)
        with Reader(tmp_path, meta) as reader:
            found = Examiner(reader, country="uk", only=["envelope-timing"]).run().observations
        assert {o.named.type for o in found if o.named.type} == expected


@pytest.mark.parametrize("seed", [1, 2])
def test_pulsed_carrier(seed: int) -> None:
    found = assert_named(
        "pulsed-carrier",
        Certainty.MEASURED,
        seed=seed,
        detectors=["pulsed-carrier"],
        rate_hz=100_000,
    )
    assert found.named.certainty == Certainty.MEASURED


@pytest.mark.parametrize(
    "change",
    [
        "reverse",
        "constant",
        "pair",
        "step",
        "overlap",
        "wrong-rhythm",
        "short",
        "no-trailer",
        "intact",
    ],
)
def test_pulsed_carrier_needs_rhythm_and_trailing_pulse(change: str) -> None:
    from airsweeper.trial import examine_iq

    rng = np.random.default_rng(73)
    iq = generators()["pulsed-carrier"].make(rng, 12)
    if change == "reverse":
        iq = iq[::-1]
    elif change in {"constant", "pair", "step", "overlap"}:
        # Repeat one complete burst and trailer every 16 ms without phase slips.
        start = np.flatnonzero(iq)[0]
        iq = np.tile(iq[start : start + 640], iq.size // 640)
        if change != "constant":
            iq = iq[:240_000]
        if change in {"step", "overlap"}:
            # After three seconds the stronger train moves by four milliseconds.
            iq[120_000:] = np.roll(iq[120_000:], 160)
        if change in {"pair", "overlap"}:
            iq += np.roll(iq, 240) * (1.0 if change == "pair" else 0.75)
        if change == "overlap":
            # One extra sample per 20,000 models a 50 ppm clock error.
            iq = np.insert(iq, np.arange(0, iq.size, 20_000), iq[::20_000])
    elif change == "wrong-rhythm":
        # Preserve the burst shape but vary the spacing between bursts.
        blocks = np.split(iq, np.flatnonzero(np.diff(np.abs(iq) > 0))[::4] + 1)
        iq = np.concatenate([np.pad(block, (0, int(rng.integers(240)))) for block in blocks])
    elif change == "no-trailer":
        # Remove only the short pulses.
        edges = np.flatnonzero(np.diff(iq != 0, prepend=False, append=False))
        for start, stop in edges.reshape(-1, 2):
            if stop - start < 40:
                iq[start:stop] = 0
    elif change == "short":
        iq = iq[:160_000]
    iq = iq + 0.03 * rng.normal(size=2 * iq.size).astype(np.float32).view(np.complex64)
    found = examine_iq(iq, 150_000_000, 40_000, detectors=["pulsed-carrier"])
    assert found
    assert not any(f.error for o in found for f in o.findings)
    assert any(o.named.type == "pulsed-carrier" for o in found) == (
        change in {"intact", "step", "overlap"}
    )
