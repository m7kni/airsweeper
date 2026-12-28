"""Only invented VHF ACARS bursts. No received messages or locations."""

import numpy as np
import pytest

from airsweeper import listen_acars, listen_fields
from airsweeper.synth import aviation
from airsweeper.synth.acars import burst, position


def test_checked_packets():
    first = burst(position())
    second = burst(None, bid="B", ack="1", label="_\x7f")
    events = listen_fields.packets(np.concatenate([first, second]), 48000, "acars")
    (t, check, report), (u, _, reply) = events
    assert check and 0.05 <= t < 0.11
    assert u - t == pytest.approx(len(first) / 48000, abs=0.001)
    assert (report["mode"], report["label"], report["ack"], report["block_id"]) == (
        "2",
        "H1",
        "NAK",
        "1",
    )
    assert report["registration"] == "TEST1A"
    assert report["message_number"] == "M01A"
    assert report["flight_id"] == "ZZ0001"
    assert report["parties"] == [
        {"role": "sender", "scheme": "registration", "value": "TEST1A"},
        {"role": "sender", "scheme": "flight", "value": "ZZ0001"},
    ]
    assert report["position_format"] == "acars"
    assert report["latitude"] == -1 / 2 and report["longitude"] == -1 / 4
    assert reply["parties"] == [{"role": "receiver", "scheme": "registration", "value": "TEST1A"}]
    assert reply["ack"] == "1" and reply["block_id"] == "B"
    assert "text" not in reply and "flight_id" not in reply


def _squitter(*, address=".......", label="SQ", bid="\0", text="02XATESTONLY", **changes):
    return burst(text, address=address, label=label, bid=bid, **changes)


@pytest.mark.parametrize("address", [".......", "\0" * 7], ids=["dots", "nul"])
def test_ground_squitter(address):
    events = list(listen_fields.packets(_squitter(address=address), 48000, "acars"))
    assert len(events) == 1
    _, check, item = events[0]
    assert check == "ARINC 618 odd parity and CRC-16/KERMIT"
    # Neither the station details nor a raw copy belong in the stored event.
    assert item == {
        "mode": "2",
        "label": "SQ",
        "direction": "uplink",
        "ack": "NAK",
        "more": False,
        "parties": [],
    }


@pytest.mark.parametrize(
    "changes",
    [
        {"bad_crc": True},
        {"bad_parity": True},
        {"label": "H1"},
        {"address": "..TEST!"},
        {"address": ".TEST1A", "bid": "B"},
        {"text": "UNRELATED"},
        {"bid": "?"},
        {"ack": "1"},
        {"more": True},
        {"text": None},
        {"text": ""},
    ],
)
def test_invalid_ground_squitter(changes):
    assert not list(listen_fields.packets(_squitter(**changes), 48000, "acars"))


def test_times_and_uplink():
    first = burst("XXXX0100020003000400XXXX", label="Q1")
    second = burst("TEST ONLY TEST", bid="A")
    (_, _, report), (_, _, reply) = listen_acars.read(np.r_[first, second], 48000, "acars")
    assert report["oooi"] == {"out": "0100", "off": "0200", "on": "0300", "in": "0400"}
    assert reply["text"] == "TEST ONLY TEST" and "flight_id" not in reply


@pytest.mark.parametrize("damage", [{"bad_crc": True}, {"bad_parity": True}])
def test_corruption(damage):
    iq = burst("TEST", **damage)
    assert not list(listen_acars.read(iq, 48000, "acars"))


def test_truncated_and_silent():
    iq = burst("TEST")
    for cut in (iq[:0], iq[:-3000], np.zeros_like(iq)):
        assert not list(listen_acars.read(cut, 48000, "acars"))


def test_invalid_reports_stay_text():
    bad_time = burst("XXXX2460020003000400XXXX", label="Q1")
    iq = np.concatenate(
        [bad_time, burst(position(), more=True), burst(position(60)), burst("TEST " + position())]
    )
    rows = [item for _, _, item in listen_acars.read(iq, 48000, "acars")]
    assert len(rows) == 4 and rows[1]["more"]
    assert all("oooi" not in item and "latitude" not in item and item["text"] for item in rows)


def test_block_across_window_boundary():
    iq = np.pad(burst("TEST" * 45), (round(3.8 * 48000), 0))
    ((delay, _, item),) = listen_acars.read(iq, 48000, "acars")
    assert 3.85 < delay < 3.91 and item["text"] == "TEST" * 45


def test_sweep_fixture():
    iq = aviation.acars(np.random.default_rng(42), 1)
    ((_, _, item),) = listen_acars.read(iq, 48000, "acars")
    assert item["text"].startswith("TEST1 ")
