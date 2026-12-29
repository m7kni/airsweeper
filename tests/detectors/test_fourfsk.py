"""Digital voice modes, all from generated signals."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace

import numpy as np
import pytest

from airsweeper import candidates
from airsweeper.catalogue import Observed
from airsweeper.detectors import fourfsk as detector
from airsweeper.examine import Examiner
from airsweeper.listen.sync import receive
from airsweeper.model import Candidate, Certainty, Span
from airsweeper.sigmf import Reader
from airsweeper.synth import fourfsk, generators, narrow_voice
from airsweeper.synth.base import IQ, Generator, fm, fsk4, speech, unit
from airsweeper.synth.scene import Placement, write_scene
from tests.harness import analyse, assert_named, evidence

CENTRE = 435_000_000
ONLY = ["fourfsk"]


def scene(
    makers: dict[str, Generator], seconds: float = 2.0, snr_db: float = 20
) -> dict[str, Observed]:
    """Several signals side by side, 100 kHz apart, and what was found at each place."""
    first = CENTRE - 50_000 * (len(makers) - 1)
    places = {name: first + 100_000 * index for index, name in enumerate(makers)}
    placed = [Placement(maker, places[name], snr_db) for name, maker in makers.items()]
    seen = analyse(placed, CENTRE + 20_000, seconds, detectors=ONLY)
    out = {}
    for name, hz in places.items():
        near = [o for o in seen if abs(o.candidate.centre_hz - hz) < 20_000]
        assert near, f"{name} was not found"
        out[name] = max(near, key=lambda o: (o.named.certainty, o.candidate.snr_db))
    return out


def variant(
    name: str, make: Callable[[np.random.Generator, float], IQ], **changes: float
) -> Generator:
    return replace(generators()[name], make=make, **changes)


def make_fm_voice(rng: np.random.Generator, seconds: float) -> IQ:
    return fm(2500 * speech(rng, round(seconds * 48_000), 48_000), 48_000)


def make_am_voice(rng: np.random.Generator, seconds: float) -> IQ:
    return unit((1 + 0.7 * speech(rng, round(seconds * 48_000), 48_000)).astype(np.complex64))


def make_carrier(rng: np.random.Generator, seconds: float) -> IQ:
    return np.ones(round(seconds * 48_000), np.complex64)


@pytest.mark.parametrize("name", ["dmr", "p25-1", "ysf", "dstar", "m17"])
def test_decoded(name: str) -> None:
    observed = assert_named(name, Certainty.DECODED, detectors=ONLY)
    found = evidence(observed, name)
    assert found is not None
    assert found.facts["carries"] == "voice"


@pytest.mark.parametrize("name", ["dpmr", "nxdn", "p25-2"])
def test_measured(name: str) -> None:
    assert_named(name, Certainty.MEASURED, detectors=ONLY)


def upside_down(make: Callable[[np.random.Generator, float], IQ]) -> Callable:
    return lambda rng, seconds: np.conj(make(rng, seconds))


def test_other_forms() -> None:
    """Forms that the generator list does not show, and signals with their spectrum turned over."""
    found = scene(
        {
            "dmr base": variant("dmr", fourfsk.make_dmr_base),
            "dmr mobile": variant("dmr", fourfsk.make_dmr_mobile),
            "dmr turned": variant("dmr", upside_down(fourfsk.make_dmr_base)),
            "nxdn wide": variant("nxdn", fourfsk.make_nxdn_wide, width_hz=8300),
            "nxdn turned": variant("nxdn", upside_down(fourfsk.make_nxdn)),
            "p25-1 turned": variant("p25-1", upside_down(fourfsk.make_p25_1)),
            "ysf turned": variant("ysf", upside_down(fourfsk.make_ysf)),
            "m17 turned": variant("m17", upside_down(fourfsk.make_m17)),
            "dstar turned": variant("dstar", upside_down(fourfsk.make_dstar)),
            "dstar late": variant("dstar", fourfsk.make_dstar_middle),
        }
    )
    for name, observed in found.items():
        wanted = name.split()[0]
        assert observed.named.type == wanted, name
        measured = wanted == "nxdn" or name == "dstar late"
        assert observed.named.certainty == (Certainty.MEASURED if measured else Certainty.DECODED)
    roles = {}
    for name in ("dmr base", "dmr mobile", "dmr turned"):
        best = evidence(found[name], "dmr")
        assert best is not None
        assert best.facts["encrypted"] is False
        roles[name] = best.facts["role"]
    assert roles == {"dmr base": "base", "dmr mobile": "mobile", "dmr turned": "base"}


def test_private_calls() -> None:
    def private_dmr(rng: np.random.Generator, seconds: float) -> IQ:
        return fourfsk.make_dmr_base(rng, seconds, 0x40)

    def private_p25(rng: np.random.Generator, seconds: float) -> IQ:
        return fourfsk.make_p25_1(rng, seconds, 0x84)

    found = scene({"dmr": variant("dmr", private_dmr), "p25-1": variant("p25-1", private_p25)})
    for name, observed in found.items():
        best = evidence(observed, name)
        assert best is not None
        assert best.facts["encrypted"] is True


def test_steady_tones_are_not_sync_words() -> None:
    """The sync words of D-STAR and EDACS are mostly 1010..., as a tone on FM is."""

    def alternating(rng: np.random.Generator, seconds: float) -> IQ:
        time = np.arange(round(seconds * 48_000)) / 48_000
        return fm(1500 * np.sin(2 * np.pi * 2400 * time), 48_000)

    maker = Generator("dmr", 48_000, 8000, (CENTRE, CENTRE), alternating)
    assert not [f for f in scene({"tone": maker})["tone"].findings if f.evidence or f.error]


def test_unknown_mode_gets_the_parent() -> None:
    """4-level FSK or GMSK with random symbols: the kind of signal is clear, the system is not."""

    def make(rate: int, inner: float) -> Generator:
        def build(rng: np.random.Generator, seconds: float) -> IQ:
            levels = rng.choice([-3.0, -1.0, 1.0, 3.0], round(seconds * rate) + 1)
            return fsk4(levels, 48_000 // rate, 48_000, inner, 0.2)

        return Generator("dmr", 48_000, 8000 if rate > 2400 else 4000, (CENTRE, CENTRE), build)

    found = scene({"2400": make(2400, 350), "4800": make(4800, 648), "6000": make(6000, 750)})
    for name, observed in found.items():
        assert observed.named.type == "digital-voice", name
        assert observed.named.certainty == Certainty.MEASURED
        best = evidence(observed, "digital-voice")
        assert best is not None
        assert best.facts["symbol_rate"] == int(name)


def test_silent_on_everything_else() -> None:
    others = {
        "fm": Generator("dmr", 48_000, 9000, (CENTRE, CENTRE), make_fm_voice),
        "am": Generator("dmr", 48_000, 6000, (CENTRE, CENTRE), make_am_voice),
        "carrier": Generator("dmr", 48_000, 3000, (CENTRE, CENTRE), make_carrier),
    }
    for name in ("dmr-tier3", "p25-control", "mpt1327", "edacs", "smartnet"):
        others[name] = generators()[name]
    for name, observed in scene(others).items():
        assert not [f.error for f in observed.findings if f.error], name
        assert not [f.evidence for f in observed.findings if f.evidence], name


def test_silent_on_noise() -> None:
    assert not [o for o in analyse([], CENTRE, 2.0, detectors=ONLY) if o.named.type]


def test_noise_in_a_channel() -> None:
    """Noise that did become a candidate: a hump of it, as wide as a voice channel."""

    def hump(rng: np.random.Generator, seconds: float) -> IQ:
        count = round(seconds * 48_000)
        noise = np.fft.fft(rng.standard_normal(count) + 1j * rng.standard_normal(count))
        noise[np.abs(np.fft.fftfreq(count, 1 / 48_000)) > 4000] = 0
        return unit(np.fft.ifft(noise))

    maker = Generator("dmr", 48_000, 8000, (CENTRE, CENTRE), hump)
    for observed in scene({str(index): maker for index in range(4)}).values():
        assert not [f for f in observed.findings if f.evidence or f.error]


def test_generators_match_published_words() -> None:
    """Code words printed in the standards, so that a shared mistake cannot hide."""
    # TS 102 361-1 figure D.1, first and last rows of the coded idle message
    idle = fourfsk.bptc(fourfsk.IDLE)[np.arange(1, 196) * 181 % 196].reshape(13, 15)
    assert "".join(map(str, idle[0])) == "000111111110100"
    assert "".join(map(str, idle[12])) == "010010101110110"
    # TS 102 361-1 table B.18 and TIA-102.BAAA-A table 5-6, first rows
    assert fourfsk.reed_solomon([1] + [0] * 8, 3, 8, 0x11D)[9:] == [0x1C, 0xBC, 0xFD]
    assert fourfsk.reed_solomon([1] + [0] * 15, 8, 6, 0x43)[16:18] == [0o51, 0o45]


def test_block_repair_continues_until_the_columns_pass() -> None:
    # The first pass turns the two wrong bits in one column into a wrong row.
    # Only a second look at the columns can put it right.
    sent = np.random.default_rng(3).integers(0, 2, 96).astype(np.uint8)
    air = fourfsk.bptc(sent)
    places = np.arange(1, 196) * 181 % 196
    for row, column in ((0, 0), (1, 0), (0, 1), (2, 1)):
        air[places[15 * row + column]] ^= 1
    read = detector.block_decode(air.astype(np.int64))
    assert read is not None
    assert read.tolist() == sent.tolist()


@pytest.mark.parametrize("errors", [0, 2])
def test_isolated_dmr_beacon_needs_exact_sync(errors: int) -> None:
    from functools import partial

    beacon = variant("dmr", partial(fourfsk.dmr_beacon, errors=errors))
    placed = [Placement(beacon, CENTRE + 101_375, 24, drift_hz=400)]
    seen = analyse(placed, CENTRE, 0.4, detectors=ONLY)
    assert seen and not any(f.error for o in seen for f in o.findings)
    hits = [f.evidence for o in seen for f in o.findings if f.evidence]
    if errors:
        assert not hits
    else:
        (hit,) = hits
        assert (hit.type, hit.certainty) == ("dmr", Certainty.MEASURED)
        assert hit.facts["role"] == "base" and hit.facts["syncs"] == 1
        assert "carries" not in hit.facts


def test_no_dmr_sync_on_noise() -> None:
    from airsweeper.channel import Channel
    from airsweeper.detectors.base import Context
    from airsweeper.detectors.fourfsk import DigitalVoice
    from airsweeper.model import Candidate, Span
    from airsweeper.synth.scene import mix

    spans = (Span(0, 2),)
    candidate = Candidate(0, -5000, 5000, 0, 6, -30, 1, spans)
    iq = mix([], 0, 48_000, 2, np.random.default_rng(42))
    channel = Channel(candidate, 48_000, iq, spans, 0.0001)
    assert not list(DigitalVoice().examine(channel, Context(0, 48_000, 2)))


@pytest.mark.parametrize("frames", [3, 4])
def test_separate_nxdn_packets(frames: int) -> None:
    from airsweeper.detectors.fourfsk import SYNC_READERS

    rng = np.random.default_rng(40)
    taps = fourfsk.spectrum_taps(fourfsk.rrc_sinc(4800), 10, 4800)
    parts = []
    for gap in (1000, 1700, 2400):
        bits = fourfsk.nxdn_bits(rng, frames)
        packet = fourfsk.four_level(bits, 10, 48000, 800, taps)
        parts.append(np.pad(packet, (gap, 500)))
    bank = receive(np.concatenate(parts))
    found = SYNC_READERS["nxdn96"](bank)
    if frames == 3:
        assert not found
    else:
        assert found and len(found[0].hits) == 12
    assert not SYNC_READERS["dpmr"](bank)


@pytest.mark.parametrize("code", ["FDFD77", "555555"])
def test_dpmr_needs_a_channel_code(code: str) -> None:
    from airsweeper.detectors.fourfsk import SYNC_READERS

    rng = np.random.default_rng(9)
    parts = []
    for _ in range(7):
        for word in ("5FF77D", code):
            parts.extend([fourfsk.hex_bits(word), fourfsk.random_bits(rng, 360)])
    taps = fourfsk.spectrum_taps(fourfsk.rrc_sinc(2400), 20, 2400)
    iq = fourfsk.four_level(np.concatenate(parts), 20, 48000, 350, taps)
    assert bool(SYNC_READERS["dpmr"](receive(iq))) is (code == "FDFD77")


@pytest.mark.parametrize(
    ("opcode", "block", "expected"),
    [
        (48, 9, "data"),
        (0, 9, "voice"),
        (48, 8, "data"),
        (0, 8, "mixed"),
        (None, 8, "data"),
        (None, 9, None),
    ],
)
def test_dmr_terminator(
    monkeypatch: pytest.MonkeyPatch, opcode: int | None, block: int, expected: str | None
) -> None:
    from airsweeper.detectors.fourfsk import SYNC_READERS

    rng = np.random.default_rng(18)
    monkeypatch.setattr(fourfsk, "link_control", lambda options: [opcode or 0] + [0] * 8)
    end = fourfsk.dmr_header(fourfsk.TERMINATOR, fourfsk.BS_DATA)
    if opcode is None:  # Intact slot type, unreadable link control.
        end[:80] ^= 1
    other = fourfsk.dmr_data(block, fourfsk.IDLE, fourfsk.BS_DATA)
    iq = fourfsk.dmr_iq(fourfsk.dmr_downlink(rng, [end] * 5, [other] * 5))
    found = SYNC_READERS["dmr"](receive(iq))
    assert found and found[0].evidence.facts.get("carries") == expected


@pytest.mark.parametrize("case", ["unchecked", "polarity", "deviation", "consistent"])
def test_fusion_needs_consistent_sync_and_a_checked_frame(case: str) -> None:
    def make(rng: np.random.Generator, seconds: float) -> IQ:
        frames = []
        for index in range(5):
            checked = index == 1 and case != "unchecked"
            info = fourfsk.fich(index) if checked else fourfsk.random_bits(rng, 200)
            bits = np.concatenate(
                [fourfsk.hex_bits("D471C9634D"), info, fourfsk.random_bits(rng, 720)]
            )
            inner = {"polarity": -900, "deviation": 450}.get(case, 900) if checked else 900
            frames.append(
                fourfsk.four_level(bits, 10, 48_000, inner, fourfsk.rrc_taps(10, 0.2, 12))
            )
        return np.concatenate(frames)[: round(seconds * 48_000)]

    observed = scene({"sync": variant("ysf", make)}, seconds=0.5)["sync"]
    found = evidence(observed, "ysf")
    if case == "consistent":
        assert found is not None and found.certainty == Certainty.MEASURED
    else:
        assert found is None


@pytest.mark.parametrize("checked", [False, True])
@pytest.mark.parametrize("inverted", [False, True])
def test_dmr_polarity_with_repeated_false_colour_votes(checked: bool, inverted: bool) -> None:
    from airsweeper.detectors.fourfsk import SYNC_READERS
    from airsweeper.synth import fourfsk as tx

    rng = np.random.default_rng(2)
    if checked:
        payload = tx.csbk(17, np.zeros(64, np.uint8))
        burst = tx.dmr_data(tx.CSBK, payload, tx.BS_DATA)
    else:
        burst = tx.dmr_data(tx.DATA_IDLE, tx.IDLE, tx.BS_DATA)
    blocks = [burst.copy() for _ in range(20)]
    for block in blocks[:8]:
        block[98:102] ^= 1  # Leave twelve readable slot types.
    # Distort the ends of three sync words to resemble embedded signalling
    # upside down. Each contributes five votes, giving 15/70 against 12/20.
    # With checked control blocks even 30/70 must lose.
    for block in blocks[12 : 18 if checked else 15]:
        block[[111, 152, 153]] ^= 1
    iq = tx.dmr_iq(tx.dmr_downlink(rng, blocks[::2], blocks[1::2]))
    found = SYNC_READERS["dmr"](receive(iq.conj() if inverted else iq))
    assert found and found[0].evidence.certainty == Certainty.DECODED
    assert found[0].evidence.facts["carries"] == ("control" if checked else "idle")


@pytest.mark.parametrize("baud", [2400, 4800])
@pytest.mark.parametrize("damage", [False, True])
def test_checked_nxdn(baud, damage):
    bank = receive(narrow_voice.nxdn(baud, damage=damage))
    found = detector.SYNC_READERS["nxdn48" if baud == 2400 else "nxdn96"](bank)
    expected = Certainty.MEASURED if damage else Certainty.DECODED
    assert found and found[0].evidence.certainty == expected


@pytest.mark.parametrize("damage", [False, True])
def test_checked_sacch(damage):
    bank = receive(narrow_voice.slow(idas=False, damage=damage))
    found = detector.SYNC_READERS["nxdn48"](bank)
    expected = Certainty.MEASURED if damage else Certainty.DECODED
    assert found and found[0].evidence.certainty == expected


@pytest.mark.parametrize("already_found", [False, True])
def test_merged_voice_channels(tmp_path, monkeypatch, already_found):
    rng = np.random.default_rng(23)
    shift = np.exp(2j * np.pi * 12500 * np.arange(48000) / 48000)
    iq = fourfsk.make_dmr_base(rng, 1.0) * shift.conj() + fourfsk.make_ysf(rng, 1.0) * shift
    middle = np.tile(narrow_voice.nxdn(4800), 4)[:48000]
    meta = write_scene(tmp_path, "demo", ((iq + middle) / 4).astype("c8"), CENTRE, 48000)
    merged = Candidate(0, CENTRE - 17500, CENTRE + 17500, CENTRE, 20, -10, 1, (Span(0, 1),))
    found = [merged]
    if already_found:
        found.append(replace(merged, id=1, low_hz=CENTRE - 5000, high_hz=CENTRE + 5000))
    monkeypatch.setattr(candidates, "find", lambda _: found)
    with Reader(tmp_path, meta) as reader:
        result = Examiner(reader, only=ONLY).run()
    assert not result.errors
    ordered = sorted(result.observations, key=lambda o: o.candidate.centre_hz)
    assert [(o.candidate.centre_hz, o.named.type) for o in ordered] == [
        (CENTRE - 12500, "dmr"),
        (CENTRE, "nxdn"),
        (CENTRE + 12500, "ysf"),
    ]


def test_fixed_tune_does_not_report_a_neighbour():
    from airsweeper.channel import Channel
    from airsweeper.detectors.base import Context

    iq = fourfsk.make_ysf(np.random.default_rng(23), 1.0)
    iq *= np.exp(2j * np.pi * 12500 * np.arange(iq.size) / 48000).astype("c8")
    merged = Candidate(0, CENTRE - 17500, CENTRE + 17500, CENTRE, 20, -10, 1, (Span(0, 1),))
    channel = Channel(merged, 48000, iq, merged.spans, 0)
    assert not list(detector.DigitalVoice().examine(channel, Context(CENTRE, 48000, 1)))


def test_neighbour_levels_and_times(tmp_path, monkeypatch):
    """A short call falls in the second retained piece of a longer recording."""
    rng = np.random.default_rng(64)
    rate = 48000
    seconds = 24
    shift = np.exp(2j * np.pi * 6250 * np.arange(seconds * rate) / rate)
    iq = 0.4 * fourfsk.make_dmr_base(rng, seconds) * shift.conj()
    short = slice(18 * rate, 19 * rate)
    iq[short] += 0.08 * fourfsk.make_ysf(rng, 1) * shift[short]
    iq += 0.002 * (rng.normal(size=iq.size) + 1j * rng.normal(size=iq.size))
    centre = CENTRE + 6250
    meta = write_scene(tmp_path, "demo", iq.astype("c8"), centre, rate)
    merged = Candidate(
        0, centre - 12000, centre + 12000, centre, 35, -12, 0.25, (Span(2, 5), Span(17, 20))
    )
    monkeypatch.setattr(candidates, "find", lambda _: [merged])
    with Reader(tmp_path, meta) as reader:
        result = Examiner(reader, only=ONLY).run()
    assert not result.errors
    channels = {o.named.type: o.candidate for o in result.observations}
    assert set(channels) == {"dmr", "ysf"}
    steady, burst = channels["dmr"], channels["ysf"]
    assert steady.snr_db - burst.snr_db == pytest.approx(14, abs=2)
    assert steady.peak_db > burst.peak_db + 8
    assert len(steady.spans) == 2
    assert steady.duty == pytest.approx(7.2 / seconds, abs=0.005)
    (span,) = burst.spans
    assert span.start == pytest.approx(18, abs=0.01)
    assert span.stop == pytest.approx(19, abs=0.01)
    assert burst.duty == pytest.approx(1 / seconds, abs=0.001)
