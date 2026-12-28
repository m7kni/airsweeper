"""Repeated keying needs consistent marks, spaces and a closing gap."""

import numpy as np
import pytest

from airsweeper.keying import Counts, read
from airsweeper.synth.keying import train


@pytest.mark.parametrize("unit", [0.01, 0.05, 0.25, 1.0, 2.0])
def test_morse_spacing(unit: float) -> None:
    envelope = train(unit, 1000)
    assert read(envelope, 1000, slow=True) == Counts(repeats=1, morse=1)
    assert read(train(unit, 1000, repeats=2), 1000, slow=True) == Counts()
    assert read(envelope[::-1], 1000, slow=True) == Counts()


def test_remote_spacing() -> None:
    envelope = train(0.0004, 10_000, remote=True)
    assert read(envelope, 10_000) == Counts(repeats=1, remote=1)
    assert read(envelope[::-1], 10_000) == Counts()
    assert read(train(0.0004, 10_000, remote=True, repeats=2), 10_000) == Counts()


def test_noise_preserves_keying_but_shuffling_breaks_it() -> None:
    rng = np.random.default_rng(447)
    for unit in (0.01, 0.1, 2.0, 0.0004):
        remote = unit == 0.0004
        rate = 10_000 if remote else 1000
        expected = Counts(repeats=1, remote=1) if remote else Counts(repeats=1, morse=1)
        envelope = train(unit, rate, remote=remote)
        for _ in range(10):
            noise = rng.normal(scale=0.04, size=envelope.size)
            received = np.abs(envelope + noise)
            assert read(received, rate, slow=not remote) == expected
            assert read(rng.permutation(received), rate, slow=not remote) == Counts()
            assert read(np.abs(noise), rate, slow=not remote) == Counts()
