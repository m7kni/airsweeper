"""Invented first-generation C/S T.001 bursts in closely trimmed channels."""

import numpy as np
import pytest
from scipy.signal import resample_poly

from airsweeper import listen_satellite
from airsweeper.synth import satellite as sat
from tests.test_listen_satellite import receive


def _national_plb(errors):
    bits = sat.beacon_message(True)
    bits[25] = 0
    bits[36:40] = [1, 0, 1, 1]
    # Annex A national protocol with default (absent) position.
    bits[58:85] = list(map(int, "011111110000001111111100000"))
    bits[85:106] = sat.bits_of(sat.crc(bits[24:85], 0b001101101100111100011, 21), 21)
    bits[106:110] = [1, 1, 0, 0]
    bits[132:144] = sat.bits_of(sat.crc(bits[106:132], 0b010100111001, 12), 12)
    expected = np.packbits(bits[112:144]).tobytes().hex()
    bits[120 : 120 + errors] ^= 1
    halves = np.outer(2.0 * bits - 1, [1, -1]).ravel()
    phase = np.r_[np.zeros(3840), np.repeat(halves, 30)]
    iq = np.pad(resample_poly(np.exp(1.1j * phase), 25, 16), 292)
    iq *= np.exp(2j * np.pi * 1400 * np.arange(iq.size) / 37500)
    return iq.astype("c8"), expected


@pytest.mark.parametrize("rate", [37500, 48000])
def test_firstburst_tight_margin(tmp_path, rate):
    raw, expected = _national_plb(1)
    iq = resample_poly(raw, rate, 37500)
    batch = receive(tmp_path, iq, rate=rate)
    assert len(batch.messages) == 1
    data = batch.messages[0]["decoded"]
    assert data["variant"] == "national PLB"
    assert data["frame_hex"][-8:] == expected
    assert not batch.positions
    rows, counts = listen_satellite.read_counted(iq, rate, "beacon-406")
    assert counts == (1, 0)
    assert rows[0][1] == "BCH-1 and BCH-2"
    assert rows[0][2]["frame_hex"][-8:] == expected


def test_firstburst_rejects_bad_second_word(tmp_path):
    iq, _ = _national_plb(3)
    batch = receive(tmp_path, iq, rate=37500)
    assert not batch.messages and not batch.positions
    assert listen_satellite.read_counted(iq, 37500, "beacon-406") == ([], (0, 1))


@pytest.mark.parametrize("rate", [12000, 24000, 48000])
@pytest.mark.parametrize("long", [False, True])
@pytest.mark.parametrize("invert", [False, True])
def test_firstburst_at_end(rate, long, invert):
    source = sat.beacon if long else sat.beacon_short
    iq = resample_poly(source(np.random.default_rng(1), 1), rate, 24000)
    # End a one-second channel exactly at the end of the 520 or 440 ms burst.
    iq = np.roll(iq, round(rate * (0.28 if long else 0.36)))
    if invert:
        iq = iq.conj()
    rows, counts = listen_satellite.read_counted(iq, rate, "beacon-406")
    assert counts == (1, 0)
    assert rows[0][2]["long"] is long
    assert rows[0][2]["self_test"] is True
    # A missing half-bit is not a complete frame.
    assert not list(listen_satellite.read(iq[: -rate // 800], rate, "beacon-406"))
