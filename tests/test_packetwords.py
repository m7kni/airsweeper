"""Count complete invented packet checks, not timing trials or retained rows."""

import numpy as np
import pytest

from airsweeper import listen_packet, listen_packet_fec
from airsweeper.synth import hdlc, packet

RATE = 48000


def _burst(mode, damaged=False, corrected=False):
    rng = np.random.default_rng(19)
    if mode == "ax25":
        bits = hdlc.frame(hdlc.ax25("TEST1", "TEST2", 3, 240, b"\0\0"))
        if damaged:
            bits[136] ^= 1  # Away from the four ones at the end of the PID.
        modem = hdlc.bell202
    else:
        word = bytearray(packet.fx_frame(b"\0\0", damage_fcs=damaged))
        if corrected:
            word[1] ^= 1
        tag = (0xC7DC0508F3D9B09E).to_bytes(8, "little")
        bits = np.unpackbits(np.frombuffer(tag + word, np.uint8), bitorder="little")
        modem = hdlc.g3ruh
    return modem(rng, np.concatenate([np.tile(hdlc.FLAG, 16), bits, np.tile(hdlc.FLAG, 4)]))


@pytest.mark.parametrize(("reader", "mode"), [(listen_packet, "ax25"), (listen_packet_fec, "fx25")])
def test_packet_checks(reader, mode):
    good = _burst(mode)
    bad = _burst(mode, damaged=True)
    silent = np.zeros_like(good)
    assert mode in reader.COUNTED_MODES
    for iq, expected in (
        (good, (1, 0)),
        (bad, (0, 1)),
        (silent, (0, 0)),
        (good[: good.size // 2], (0, 0)),
        (np.concatenate([good, bad, good]), (2, 1)),
    ):
        rows, counts = reader.read_counted(iq, RATE, mode)
        assert counts == expected
        assert rows == list(reader.read(iq, RATE, mode))
        assert [row[2]["info_hex"] for row in rows] == ["0000"] * expected[0]


def test_packet_checks_corrected_word_crossing_block_boundary():
    burst = _burst("fx25", corrected=True)
    iq = np.concatenate([np.zeros(4 * RATE - 1200, dtype="c8"), burst])
    rows, counts = listen_packet_fec.read_counted(iq, RATE, "fx25")
    assert counts == (1, 0)
    assert [row[2]["info_hex"] for row in rows] == ["0000"]


def test_packet_checks_unavailable():
    assert "il2p" in listen_packet_fec.COUNTED_MODES
    assert "ax25" not in listen_packet_fec.COUNTED_MODES
    with pytest.raises(ValueError, match="il2p or fx25"):
        listen_packet_fec.read_counted(packet.modem("c4"), RATE, "ax25")
