"""IL2P end-to-end checks on invented amateur frames with empty information fields."""

import numpy as np
import pytest

from airsweeper import listen_fields, listen_packet_fec
from airsweeper.synth import packet
from airsweeper.synth.base import bits_of, fm
from airsweeper.synth.packet import RATE


def _burst(*, four=False, baseline=False, damage=0, repair=False):
    data = bytearray(packet.il_frame(b"", transparent=True, baseline=baseline))
    data[-1] ^= damage
    if repair:
        data[15] ^= 1
    sync = bits_of(0x5D57DF7F, 32) if four else bits_of(0xF15E48, 24)
    edge = np.tile(bits_of(1, 2), 48)
    bits = np.concatenate([edge, sync, np.unpackbits(np.frombuffer(data, np.uint8)), edge])
    if four:
        levels = np.array([1, 3, -1, -3])[2 * bits[::2] + bits[1::2]] * 650.0
    else:
        levels = np.where(bits, 1200.0, -1200.0)
    return fm(np.repeat(levels, RATE // 4800), RATE)


@pytest.mark.parametrize("four", [False, True])
@pytest.mark.parametrize("baseline", [False, True])
def test_il2p_checks(four, baseline):
    good = _burst(four=four, baseline=baseline)
    # Change a complete Hamming symbol to a different valid one, not a repairable bit.
    bad = _burst(four=four, baseline=baseline, damage=0x71)
    repaired = _burst(four=four, baseline=baseline, repair=True)
    for iq, expected in (
        (good, (1, 0)),
        (bad, (0, 1)),
        (repaired, (1, 0)),
        (np.concatenate([good, bad, good]), (2, 1)),
        (np.zeros_like(good), (0, 0)),
        (good[: good.size // 2], (0, 0)),
    ):
        visible, counts = listen_fields.packets_with_checks(iq, RATE, "il2p")
        assert counts == expected
        rows = list(visible)
        assert [row[2]["info_hex"] for row in rows] == [""] * expected[0]
        assert rows == list(listen_fields.packets(iq, RATE, "il2p"))


@pytest.mark.parametrize(("damage", "expected"), [(0, (1, 0)), (0x71, (0, 1))])
def test_il2p_quiet_shoulders_do_not_set_the_slicer(damage, expected):
    # Filter round-off outside the burst has a phase but no usable signal.
    iq = np.pad(_burst(damage=damage), 10000)
    phase = np.arange(iq.size) * (2 * np.pi * 5000 / RATE)
    iq += (np.exp(1j * phase) * 1e-6).astype(iq.dtype)
    rows, counts = listen_packet_fec.read_counted(iq, RATE, "il2p")
    assert counts == expected
    assert len(rows) == expected[0]


def test_il2p_checks_at_window_edge():
    iq = np.pad(_burst(damage=0x71), (4 * RATE - 1300, 0))
    assert listen_packet_fec.read_counted(iq, RATE, "il2p") == ([], (0, 1))


@pytest.mark.parametrize("name", ["c4", "afsk", "bpsk", "qpsk", "1200", "2400", "4800", "9600"])
def test_il2p_checks_one_per_modem_frame(name):
    rows, counts = listen_packet_fec.read_counted(packet.modem(name), RATE, "il2p")
    assert counts == (1, 0)
    assert [check for _, check, _ in rows] == ["RS and AX.25 FCS"]
