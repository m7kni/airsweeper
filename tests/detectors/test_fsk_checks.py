"""Synthetic checked packets through sweep, listen and measurement discovery."""

import numpy as np
import pytest
from scipy import signal

from airsweeper import listen_devices, listen_fields
from airsweeper.model import Certainty
from airsweeper.synth.fsk_checks import RATE, packet
from tests.harness import assert_named, evidence

CASES = [
    ("fsk-9600-crc8", 9600, 128, "0x2dd4", "crc8-0x07"),
    ("manchester-15625-crc10", 15625, 91, "0x54cd", "crc10-0x08f"),
    ("manchester-16000-crc8", 16000, 56, "0x4c", None),
]


@pytest.mark.parametrize(("mode", "baud", "size", "sync", "check"), CASES)
def test_sweep(mode, baud, size, sync, check):
    expected = Certainty.DECODED if check else Certainty.MEASURED
    observed = assert_named(mode, expected, snr_db=15, detectors=["srd-split", "fsk-checks"])
    hit = evidence(observed, mode)
    assert hit and hit.certainty == expected
    assert not hit.content
    assert hit.facts == {
        "symbol_rate": baud,
        "frame_bits": size,
        "sync": sync,
        "check": check or "crc8-0x1d",
    }


@pytest.mark.parametrize(("mode", "baud", "size", "sync", "check"), CASES)
@pytest.mark.parametrize("rate", [100000, 250000])
def test_channel(mode, baud, size, sync, check, rate):
    def cut(bad):
        wave = packet(np.random.default_rng(12), baud, bad=bad)
        x = signal.resample_poly(np.pad(wave, 10000), rate, RATE)
        return x if rate == 100000 or baud == 16000 else x.conj()

    x = cut(False)
    [(delay, passed, row, *_)] = listen_devices.packets(x, rate, mode)
    assert delay == pytest.approx(0.05, abs=0.002)
    assert passed == check
    assert row["frame_bits"] == size and row["sync"] == sync
    assert row["symbol_rate"] == baud
    assert row["certainty"] == ("decoded" if check else "measured")
    assert ("content" in row) == bool(check)
    assert list(listen_fields.packets(x, rate, mode)) == [(delay, passed, row)]
    assert not list(listen_devices.packets(cut(True), rate, mode))
    assert not list(listen_devices.packets(x[: round(0.054 * rate)], rate, mode))


def test_long_measurement_across_listen_window():
    wave = packet(np.random.default_rng(41), 16000, long=True)
    x = np.pad(wave, (RATE - 1000, 10000))
    [(delay, check, row, *_)] = listen_devices.packets(x, RATE, "manchester-16000-crc8")
    assert delay == pytest.approx(0.995, abs=0.002)
    assert check is None
    assert row == {
        "sync": "0xb3",
        "frame_bits": 128,
        "symbol_rate": 16000,
        "certainty": "measured",
        "check": "crc8-0x1d",
    }


@pytest.mark.parametrize(("mode", "baud", "size", "sync", "check"), CASES)
def test_framing_required_despite_intact_check(mode, baud, size, sync, check):
    wave = packet(np.random.default_rng(17), baud)
    if baud == 9600:
        # Leave the sync, length, body and check intact, but cut the training short.
        wave = wave[round(50 * RATE / baud) :]
    else:
        # Keep all protected bits and remove the closing Manchester violation.
        wave = wave[: -round((2 if baud == 15625 else 4) * RATE / baud)]
    assert not list(listen_devices.packets(np.pad(wave, 10000), RATE, mode))
