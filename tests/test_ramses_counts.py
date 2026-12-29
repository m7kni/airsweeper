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


def _weak(*, bad=False):
    rng = np.random.default_rng(0)
    iq = np.pad(ramses(rng, bad=bad), (4000, 4000))
    noise = rng.standard_normal(2 * iq.size).view("c16")
    return (iq + noise * (10 ** (-6 / 20) / np.sqrt(2))).astype("c8")


def test_ramses_tone_recovery():
    from airsweeper import listen_fields

    # The discriminator misses this weak burst. Its tone decisions should
    # produce the same fields as the clean packet, even through dispatch.
    clean = np.pad(ramses(np.random.default_rng(0)), (4000, 4000))
    [(start, check, fields)] = listen_home.read(clean, RATE, "ramses2")
    assert fields["parties"] and "measurements" in fields
    iq = _weak()
    rows, counts = listen_home.read_counted(iq, RATE, "ramses2")
    assert counts == (1, 0)
    [(delay, recovered, data)] = rows
    # The primary estimates the clock (38400.025 here). The tone bank
    # uses the nominal baud rate. All other fields must match exactly.
    assert fields["symbol_rate"] == pytest.approx(38400, abs=1)
    assert (recovered, data) == (check, fields | {"symbol_rate": 38400})
    assert delay == pytest.approx(start, abs=0.0002)
    assert list(listen_fields.packets(iq, RATE, "ramses2")) == rows
    at = round(delay * RATE)
    assert listen_home.read_counted(iq, RATE, "ramses2", owned=(0, at)) == ([], (0, 0))
    assert listen_home.read_counted(iq, RATE, "ramses2", owned=(at, len(iq))) == (rows, counts)


def test_ramses_tone_rejection():
    iq = _weak(bad=True)
    assert listen_home.read_counted(iq, RATE, "ramses2") == ([], (0, 1))


def test_ramses_count_scope():
    assert frozenset({"ramses2"}) == listen_home.COUNTED_MODES
    with pytest.raises(ValueError):
        listen_home.read_counted(np.zeros(0, np.complex64), RATE, "x3d")
