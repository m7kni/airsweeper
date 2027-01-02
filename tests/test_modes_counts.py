"""Independent CRC verdicts on invented Mode S traffic, not timing trials."""

from types import SimpleNamespace

import numpy as np
import pytest

from airsweeper import listen_fields, listen_modes
from airsweeper.harvest.events import packet_events
from airsweeper.sigmf import Meta
from airsweeper.synth import listen_modes as tx
from airsweeper.synth import modes

RATE = 4_000_000


@pytest.mark.parametrize("mode", ["ads-b", "mode-s"])
def test_modes_direct_checks(mode):
    first, last = tx.squitter(0), tx.squitter(0, df=18)
    iq = tx.traffic(first, tx.squitter(0, damaged=True), last)
    # The damaged frame straddles the reader's 20 ms boundary.
    iq = np.pad(iq, (RATE // 50 - 4500, 0))
    assert mode in getattr(listen_modes, "COUNTED_MODES", ())
    rows, counts = listen_modes.read_counted(iq, RATE, mode)
    assert counts == (2, 1)
    assert rows == list(listen_fields.packets(iq, RATE, mode))
    assert [data["frame_hex"] for _, _, data in rows] == [
        np.packbits(bits).tobytes().hex() for bits in (first, last)
    ]
    meta = Meta("generated", "cf32_le", RATE, 1_090_000_000, 0, "2000-01-01T00:00:00Z", "gen")
    channel = SimpleNamespace(
        times=[SimpleNamespace(start=0)], candidate=SimpleNamespace(centre_hz=1_090_000_000)
    )
    events = packet_events(meta, channel, f"packet-{mode}", False, rows)
    assert [(kind, item["decoded"]) for kind, item in events] == [
        ("messages", {}),
        ("messages", {}),
    ]


def test_modes_mixed_parity():
    iq = tx.replies(repeat=True)
    rows, counts = listen_modes.read_counted(iq, RATE, "mode-s")
    assert counts == (1, 0)
    assert [check for _, check, _ in rows] == ["CRC-24/PI", "CRC-24", "CRC-24/AP", "CRC-24/AP"]
    assert (
        rows[1][2]["frame_hex"]
        == np.packbits(modes._acquisition(modes.AIRCRAFT[0])).tobytes().hex()
    )
    assert "frame_hex" not in rows[0][2]
    assert all(data["frame_hex"] == rows[2][2]["frame_hex"] for _, _, data in rows[2:])
    assert listen_modes.read_counted(iq, RATE, "ads-b") == ([], (0, 0))


def test_modes_all_call_overlay_is_not_a_direct_check():
    head = modes._acquisition(modes.AIRCRAFT[0])[:32]
    # A clean all-call, two legal non-zero PI overlays and two invalid codes.
    iq = tx.traffic(*(modes._frame(head, code) for code in (0, 1, 17, 16, 80)))
    rows, counts = listen_modes.read_counted(iq[::2], RATE // 2, "mode-s")
    assert counts == (1, 2)
    assert [check for _, check, _ in rows] == ["CRC-24", "CRC-24/PI", "CRC-24/PI"]


def test_modes_crc_before_address_filter():
    iq = tx.traffic(tx.squitter(0, address=0), tx.squitter(0, address=0, damaged=True))
    assert listen_modes.read_counted(iq, RATE, "ads-b") == ([], (1, 1))


def test_modes_incomplete_and_quiet():
    iq = tx.traffic(tx.squitter(0, damaged=True))
    assert listen_modes.read_counted(iq, RATE, "ads-b") == ([], (0, 1))
    for channel in (iq[:680], np.zeros_like(iq)):
        assert listen_modes.read_counted(channel, RATE, "ads-b") == ([], (0, 0))
