"""Separate OOK data from the apparent pulses of other signals."""

import pytest

from airsweeper.model import Certainty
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


@pytest.mark.parametrize("seed", [53, 79])
def test_noise_has_no_ook_name(seed: int) -> None:
    seen = analyse([], 434_000_000, 1.0, seed=seed, detectors=["srd"])
    assert all(o.named.type != "ook-device" for o in seen)
