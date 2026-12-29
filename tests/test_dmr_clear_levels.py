"""Clear DMR signalling with a noisy or unrepresentative sync."""

import numpy as np
import pytest

from airsweeper import listen_dmr
from airsweeper.synth import fourfsk
from airsweeper.synth.dmr_data import short_control, signalling


def _vary_levels(rng, iq, scale, sync_scale):
    # Change either the whole transmission or just the 24 sync symbols of
    # burst three. The latter can spoil the payload decisions or the slot code.
    phase = np.unwrap(np.angle(iq.astype(np.complex128)))
    steps = np.diff(phase, prepend=phase[0]) * scale
    start = 2 * 1440 + 660
    steps[start : start + 240] *= sync_scale
    noise = rng.standard_normal(iq.size) + 1j * rng.standard_normal(iq.size)
    return np.exp(1j * np.cumsum(steps)) + 0.5 * noise


@pytest.mark.parametrize(("kind", "seed"), [(3, 79), (3, 215), (6, 47), (6, 8)])
@pytest.mark.parametrize(("scale", "sync_scale"), [(1, 0.76), (0.77, 1), (1.23, 1)])
def test_one_checked_burst_at_varying_levels(kind, seed, scale, sync_scale):
    rng = np.random.default_rng(seed)
    body = bytes([0xBD, 0, 1, 2, 3, 4, 5, 6, 7, 8] if kind == 3 else [2, 0, 0, 0, 2, 0, 0, 1, 0, 0])
    iq = signalling(rng, [(kind, body)])
    rows, counts = listen_dmr.read(_vary_levels(rng, iq, scale, sync_scale), 48000)
    assert counts == (1, 0)
    [(at, check, fields)] = rows
    assert at == pytest.approx((2 * 1440 + 660) / 48000, abs=0.0002)
    assert check == "DMR slot Golay and CRC-16"
    assert (fields["slot_type"], fields["colour"]) == (kind, fourfsk.COLOUR)
    assert bytes.fromhex(fields["frame_hex"])[:10] == body


def _voice(kind, seed, scale=1, sync_scale=0.76, *, options=0, wrong_mask=False):
    rng = np.random.default_rng(seed)
    burst = fourfsk.dmr_header(kind, fourfsk.BS_DATA, options)
    if wrong_mask:
        other = fourfsk.dmr_header(3 - kind, fourfsk.BS_DATA, options)
        # Keep both halves of the slot code. Change only the coded payload.
        burst[:98], burst[-98:] = other[:98], other[-98:]
    idle = fourfsk.dmr_data(fourfsk.DATA_IDLE, fourfsk.IDLE, fourfsk.BS_DATA)
    bits = fourfsk.dmr_downlink(rng, [idle, burst, idle], [idle] * 3)
    return _vary_levels(rng, fourfsk.dmr_iq(bits), scale, sync_scale)


@pytest.mark.parametrize(("kind", "seed"), [(1, 40), (1, 83), (2, 29), (2, 83)])
@pytest.mark.parametrize(("scale", "sync_scale"), [(1, 0.76), (0.77, 1), (1.23, 1)])
def test_one_clear_voice_link_at_varying_levels(kind, seed, scale, sync_scale):
    rows, counts = listen_dmr.read(_voice(kind, seed, scale, sync_scale), 48000)
    assert counts == (0, 0)  # Link control uses RS, so it contributes no CRC count.
    [(at, check, fields)] = rows
    assert at == pytest.approx((2 * 1440 + 660) / 48000, abs=0.0002)
    assert check == "slot Golay, BPTC and RS(12,9)"
    assert fields["type"] == ("voice link header" if kind == 1 else "voice link terminator")
    assert (fields["slot_type"], fields["colour"]) == (kind, fourfsk.COLOUR)
    assert bytes.fromhex(fields["frame_hex"]) == bytes(fourfsk.link_control())


@pytest.mark.parametrize(("kind", "seed"), [(1, 40), (2, 29)])
def test_voice_retry_requires_the_right_mask(kind, seed):
    assert listen_dmr.read(_voice(kind, seed, wrong_mask=True), 48000) == ([], (0, 0))


# Signals that only the retry could read: they appear if its privacy check is taken out.
@pytest.mark.parametrize(("kind", "seed"), [(1, 118), (2, 133)])
def test_voice_retry_never_adds_a_protected_link(kind, seed):
    assert listen_dmr.read(_voice(kind, seed, options=0x40), 48000) == ([], (0, 0))


def test_control_crc_in_a_data_header_fails_once_per_burst():
    message = fourfsk.csbk(61, fourfsk.bits_of(123, 64))
    wrong = fourfsk.dmr_data(6, message, fourfsk.BS_DATA)
    idle = fourfsk.dmr_data(fourfsk.DATA_IDLE, fourfsk.IDLE, fourfsk.BS_DATA)
    downlink = fourfsk.dmr_downlink(
        np.random.default_rng(13), [idle, *[wrong] * 8, idle], [idle] * 10
    )
    assert listen_dmr.read(fourfsk.dmr_iq(downlink), 48000) == ([], (0, 8))


@pytest.mark.parametrize("make", [fourfsk.make_nxdn, fourfsk.make_dpmr, fourfsk.make_ysf])
def test_other_four_level_signals_do_not_pass(make):
    iq = make(np.random.default_rng(7), 1)
    assert listen_dmr.read(iq, 48000) == ([], (0, 0))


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
