"""Separate OOK data from the apparent pulses of other signals."""

import numpy as np
import pytest

from airsweeper.channel import Channel
from airsweeper.detectors.base import Context
from airsweeper.detectors.srd import ShortRange
from airsweeper.model import Candidate, Certainty, Span
from airsweeper.synth.keying import train
from airsweeper.trial import analyse, one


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


@pytest.mark.parametrize("seed", [53, 79])
def test_noise_has_no_ook_name(seed: int) -> None:
    seen = analyse([], 434_000_000, 1.0, seed=seed, detectors=["srd"])
    assert all(o.named.type != "ook-device" for o in seen)
