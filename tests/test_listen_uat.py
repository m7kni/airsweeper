"""Exercise UAT from invented RF through the private packet adapter."""

import numpy as np
import pytest
from scipy.signal import resample_poly

from airsweeper import listen_devices, listen_uat
from airsweeper.synth.uat import RATE, aircraft, ground


def test_mixed_channel():
    short = aircraft(errors=2)
    uplink = ground(errors=3)
    iq = resample_poly(np.concatenate([short, uplink, aircraft(kind=1, qualifier=1)]), 2, 5)
    first, second, third = listen_devices.packets(iq, 2_500_000, "uat")
    for row in (first, second, third):
        assert row[1] == "Reed-Solomon"
        assert row[3] == "listen_uat"
    assert second[0] - first[0] == pytest.approx(len(short) / RATE, abs=2e-6)
    assert third[0] - second[0] == pytest.approx(len(uplink) / RATE, abs=2e-6)
    report = first[2]
    assert report["parties"] == [{"role": "sender", "scheme": "icao24", "value": "010203"}]
    assert report["latitude"] == -180 / 8
    assert report["longitude"] == -360 / 4
    assert report["altitude_m"] == pytest.approx(304.8)
    assert report["altitude_source"] == "geometric"
    assert report["position_format"] == "uat"
    assert len(bytes.fromhex(second[2]["frame_hex"])) == 432
    assert {k: v for k, v in second[2].items() if k != "frame_hex"} == {
        "type": "uat",
        "variant": "fis-b",
        "slot_id": 7,
        "products": [{"product_id": 413, "segmented": False}],
    }
    assert third[2]["payload_type"] == 1
    assert "icao" not in third[2]
    assert third[2]["parties"][0]["scheme"] == "uat-1"


def test_short_cut_needs_the_whole_basic_frame():
    burst = aircraft()
    # Keep four guard bits on either side, less than the sweep's search window.
    cut = burst[12 * 6 : -44 * 6]
    ((_, _, fields),) = listen_uat.read(cut, RATE, "uat")
    assert fields["payload_type"] == 0
    assert not list(listen_uat.read(cut[: -6 * 6], RATE, "uat"))


@pytest.mark.parametrize("iq", [aircraft(fix=False), aircraft(kind=31)])
def test_no_invented_fix(iq):
    ((_, _, fields),) = listen_uat.read(iq, RATE, "uat")
    assert fields["icao"] == "010203"
    assert "latitude" not in fields and "longitude" not in fields
    assert "altitude_m" not in fields


@pytest.mark.parametrize("iq", [ground(valid=False), ground(overrun=True)])
def test_no_products_from_invalid_application_data(iq):
    ((_, _, fields),) = listen_uat.read(iq, RATE, "uat")
    assert len(bytes.fromhex(fields["frame_hex"])) == 432
    assert {k: v for k, v in fields.items() if k != "frame_hex"} == {
        "type": "uat",
        "variant": "ground",
        "slot_id": 7,
    }


@pytest.mark.parametrize("iq", [aircraft(errors=10), ground(errors=13), ground()[:-1000]])
def test_no_message_without_complete_checked_words(iq):
    assert not list(listen_uat.read(iq, RATE, "uat"))
