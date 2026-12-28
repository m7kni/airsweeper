"""Clear DMR broadcast Short LC under a brief fade on the first sync."""

import numpy as np
import pytest

from airsweeper import listen_dmr
from airsweeper.synth.dmr_data import short_control


def _faded(seed, damage=""):
    rng = np.random.default_rng(seed)
    iq = short_control(rng, 2 << 24, damage=damage)
    # The first fragment precedes burst three. Fade its 24-symbol sync only.
    start = 2 * 1440 + 660
    iq[start : start + 240] *= 0.8
    return iq + 0.5 * (rng.normal(size=iq.size) + 1j * rng.normal(size=iq.size))


def _check_broadcast(iq):
    rows, counts = listen_dmr.read(iq, 48000)
    assert counts == (1, 0)
    [(_, check, fields)] = rows
    assert "CRC-8" in check
    assert fields["type"] == "short link control"
    assert int(fields["frame_hex"], 16) >> 12 == 2 << 24


@pytest.mark.parametrize("seed", [6, 50, 83, 88])
def test_weak_sync_preserves_broadcast(seed):
    _check_broadcast(_faded(seed))


@pytest.mark.parametrize("scale", [0.75, 1.0, 1.25])
def test_scaled_deviation_keeps_one_broadcast(scale):
    iq = short_control(np.random.default_rng(17), 2 << 24)
    phase = np.unwrap(np.angle(iq.astype(np.complex128)))
    _check_broadcast(np.exp(1j * phase * scale))


@pytest.mark.parametrize("damage", ["crc", "parity", "tact"])
def test_weak_sync_still_requires_all_checks(damage):
    assert not listen_dmr.read(_faded(50, damage), 48000)[0]


def test_no_broadcast_in_quiet_or_noise():
    rng = np.random.default_rng(27)
    quiet = np.zeros(48000, dtype=np.complex64)
    noise = rng.normal(size=quiet.size) + 1j * rng.normal(size=quiet.size)
    for iq in (quiet, noise):
        assert not listen_dmr.read(iq, 48000)[0]
