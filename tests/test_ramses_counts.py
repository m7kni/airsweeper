"""RAMSES II checks through the home reader, using only invented frames."""

import numpy as np
import pytest

from airsweeper import listen_home
from airsweeper.synth.srd import ramses

RATE = 460_800


@pytest.mark.parametrize(
    ("parts", "counts"),
    [
        (({},), (1, 0)),
        (({"bad": True},), (0, 1)),
        (({"bad_length": True},), (0, 0)),
        ((), (0, 0)),
        (({"bad": True}, {}, {"bad": True}), (1, 2)),
        (({}, {}), (2, 0)),
    ],
)
def test_ramses_check_totals(parts, counts):
    # Contiguous frames share a burst and a clock. Even identical repeats at
    # different offsets are separate attempts, but sampling phases are not.
    silence = np.zeros(RATE // 100, np.complex64)
    waves = [ramses(np.random.default_rng(42), **options) for options in parts]
    iq = np.concatenate([silence, *waves, silence])
    expected = list(listen_home.read(iq, RATE, "ramses2"))
    assert [check for _, check, _ in expected] == ["sum8 sum-zero"] * counts[0]
    rows, actual = listen_home.read_counted(iq, RATE, "ramses2")
    assert actual == counts
    assert rows == expected


def test_ramses_count_scope():
    assert frozenset({"ramses2"}) == listen_home.COUNTED_MODES
    with pytest.raises(ValueError):
        listen_home.read_counted(np.zeros(0, np.complex64), RATE, "x3d")
