"""Separate OOK data from the apparent pulses of other signals."""

from dataclasses import replace
from functools import partial

import numpy as np
import pytest

from airsweeper.channel import Channel
from airsweeper.detectors.base import Context
from airsweeper.detectors.srd import ShortRange
from airsweeper.model import Candidate, Certainty, Span
from airsweeper.synth import generators
from airsweeper.synth.gen2 import inventory, query
from airsweeper.synth.keying import train
from airsweeper.synth.scene import Placement
from airsweeper.trial import analyse, examine_iq, one


@pytest.mark.parametrize(
    ("kind", "snr", "seed"),
    [
        ("rfid-uhf", 10, 10004),
        ("rfid-uhf", 20, 20001),
        ("rfid-uhf", 20, 20005),
        ("manchester-7812", 20, 20001),
    ],
)
def test_no_ook_from_inventory_pauses_or_frequency_shifts(kind: str, snr: int, seed: int) -> None:
    near, seen = one(kind, snr, seed=seed, detectors=["srd", "rfid-gen2"])
    assert near is not None
    if snr == 20:
        assert near.named.type == kind
    assert "ook-device" not in [o.named.type for o in seen]


@pytest.mark.parametrize(
    ("kind", "seed", "level"),
    [
        ("ook-device", 10004, Certainty.MEASURED),
        ("ook-device", 10007, Certainty.LIKELY),
        # Without a specific decoder the same unchecked pulse code is still OOK.
        ("sensor-remote", 10002, Certainty.MEASURED),
    ],
)
def test_generic_pulse_code(kind: str, seed: int, level: Certainty) -> None:
    near, _ = one(kind, 10, seed=seed, detectors=["srd"])
    assert near and near.named.type == "ook-device"
    assert near.named.certainty >= level


@pytest.mark.parametrize("vary", ["marks", "spaces", "both"])
@pytest.mark.parametrize("seed", [31, 59])
def test_short_words_with_jitter_still_give_likely_ook(vary: str, seed: int) -> None:
    rate = 100_000
    rng = np.random.default_rng(seed)
    # Six marks per word. Some copies lose the leading mark; both edges
    # and the long space between words vary independently.
    wave = train(0.0004, rate, repeats=9)
    edges = np.flatnonzero(np.diff(wave)) + 1
    words = np.diff(edges).reshape(-1, 6, 2)
    if vary == "marks":
        words[:, :-1, 1] = 40
    if vary == "spaces":
        words[:, :, 0] = 40
    lengths = np.concatenate([word[1:] if i % 3 == 1 else word for i, word in enumerate(words)])
    lengths += rng.integers(-2, 3, size=lengths.shape)
    iq = np.repeat(np.tile([1, 0], len(lengths)), lengths.ravel()).astype(np.complex64)
    seconds = len(iq) / rate
    spans = (Span(0, seconds),)
    candidate = Candidate(0, -5000, 5000, 0, 20, 20, 0.5, spans)
    channel = Channel(candidate, rate, iq, spans, 0.001)
    hits = ShortRange().examine(channel, Context(0, rate, seconds))
    assert [(hit.type, hit.certainty) for hit in hits] == [("ook-device", Certainty.LIKELY)]


@pytest.mark.parametrize("noise_power", [0.0, 0.25])
def test_short_words_on_a_tone_survive_variable_long_pauses(noise_power: float) -> None:
    rate = 100_000
    wave = train(0.0004, rate, repeats=12)
    lengths = np.diff(np.flatnonzero(np.diff(wave))).reshape(-1, 6, 2)
    # A real two-width mark alphabet, but spaces as diffuse as inventory
    # pauses. Keep the carrier off centre to exercise phase advance.
    lengths[:, :-1, 1] = np.r_[np.linspace(280, 340, 30), np.linspace(400, 480, 30)].reshape(12, 5)
    lengths[:, -1, 1] = 3000
    envelope = np.repeat(np.tile([1, 0], 72), lengths.ravel())
    tone = np.exp(2j * np.pi * 1500 * np.arange(envelope.size) / rate)
    rng = np.random.default_rng(61)
    noise = rng.normal(size=tone.size) + 1j * rng.normal(size=tone.size)
    iq = (envelope * tone + noise * np.sqrt(noise_power / 2)).astype(np.complex64)
    seconds = len(iq) / rate
    spans = (Span(0, seconds),)
    candidate = Candidate(0, -5000, 5000, 0, 20, 20, 0.5, spans)
    channel = Channel(candidate, rate, iq, spans, noise_power)
    hits = ShortRange().examine(channel, Context(0, rate, seconds))
    assert [(hit.type, hit.certainty) for hit in hits] == [("ook-device", Certainty.LIKELY)]


@pytest.mark.parametrize("seed, jitter", [(2, 0.2), (21, 0.2), (25, 0.2), (21, 0.1)])
@pytest.mark.parametrize("remote", [False, True])
def test_inventory_sidebands_are_not_remote_words(seed: int, jitter: float, remote: bool) -> None:
    centre = 866_000_000
    # Overlap the sideband near -81 kHz in the first scene. The other
    # scenes have apparent pulses on the far side of the reader too.
    control = centre - (81_000 if jitter == 0.2 else 104_000)
    signals = generators()
    signal = replace(signals["rfid-uhf"], make=partial(inventory, jitter=jitter))
    scene = [Placement(signal, centre, 15)]
    if remote:
        scene.append(Placement(signals["ook-device"], control, 22))
    seen = analyse(scene, centre, 1.0, seed)
    (reader,) = [o for o in seen if o.named.type == "rfid-uhf"]
    assert abs(reader.candidate.centre_hz - centre) < 4_000
    assert reader.named.certainty == Certainty.MEASURED
    assert not any(f.error for o in seen for f in o.findings if f.detector == "srd")
    words = [o for o in seen if o.named.type == "ook-device"]
    assert len(words) == int(remote), "inventory sideband named as a remote"
    if remote:
        assert abs(words[0].candidate.centre_hz - control) < 4_000
        assert words[0].named.certainty == Certainty.MEASURED


@pytest.mark.parametrize("seed", [53, 79])
def test_noise_has_no_ook_name(seed: int) -> None:
    seen = analyse([], 434_000_000, 1.0, seed=seed, detectors=["srd"])
    assert all(o.named.type != "ook-device" for o in seen)


@pytest.mark.parametrize("remote", [False, True])
@pytest.mark.parametrize("repeated", ["single", "continuous", "gaps"])
def test_reader_sideband_and_simultaneous_short_word(remote, repeated):
    # Two different round lengths look like a keyed alphabet. Put an
    # independent short word on one of the reader's sidebands.
    centre, rate = 866_000_000, 2_000_000
    rng = np.random.default_rng(1)
    packet = query(24, "DSB")
    iq = np.ones(rate // 2, np.complex64)
    at = 3000
    while at + len(packet) < len(iq):
        iq[at : at + len(packet)] = packet
        at += rng.choice([4800, 11600])
    noise = rng.normal(size=len(iq)) + 1j * rng.normal(size=len(iq))
    iq = ((iq + 0.01 * noise) * 0.5).astype(np.complex64)
    offset = 290_000
    if remote:
        word = (
            train(0.0004, rate, repeats=6, remote=True)
            if repeated == "gaps"
            else train(0.0004, rate, repeats=16)
        )
        iq[: len(word)] += 0.12 * word * np.exp(2j * np.pi * offset * np.arange(len(word)) / rate)
    if repeated == "gaps":
        iq = np.pad(iq, (0, 80000))
    if repeated != "single":
        iq = np.tile(iq, 3)
    seen = examine_iq(iq, centre, rate)
    assert sum(o.named.type == "rfid-uhf" for o in seen) == 1
    words = [
        o
        for o in seen
        if o.named.type == "ook-device" and abs(o.candidate.centre_hz - centre - offset) < 4000
    ]
    assert len(words) == int(remote)
    if remote:
        assert words[0].named.certainty == (
            Certainty.MEASURED if repeated == "gaps" else Certainty.LIKELY
        )
