import numpy as np
import pytest

from airsweeper import listen_fields
from airsweeper.detectors import packet
from airsweeper.synth.hdlc import ax25
from airsweeper.synth.packet import RATE, fx_frame, generate, il_frame, modem


@pytest.mark.parametrize("mode", ["il2p", "fx25"])
def test_frames(mode):
    rng = np.random.default_rng(2)
    iq = generate(rng, 1, fx=mode == "fx25")
    frames = list(listen_fields.packets(iq, RATE, mode))
    assert len(frames) >= 3
    assert len({row[2]["frame_hex"] for row in frames}) == len(frames)
    counted, totals = listen_fields.packets_with_checks(iq, RATE, mode)
    assert list(counted) == frames
    assert totals == (len(frames), 0)
    dst, src, speed = ("TEST1", "TEST2", 9600) if mode == "fx25" else ("TEST2", "TEST1", 4800)
    raw = ax25(dst, src, 3, 240, np.random.default_rng(2).bytes(24))
    _, check, first = frames[0]
    assert (check, first["speed"], first["frame_hex"]) == ("RS and AX.25 FCS", speed, raw.hex())
    assert not list(listen_fields.packets(rng.permutation(iq), RATE, mode))
    shifted = iq * np.exp(2j * np.pi * 18000 / RATE * np.arange(len(iq)))
    assert not list(listen_fields.packets(shifted, RATE, mode))


@pytest.mark.parametrize("name", ["c4", "afsk", "bpsk", "qpsk", "1200", "2400", "4800", "9600"])
def test_alternate_modems(name):
    (event,) = listen_fields.packets(modem(name), RATE, "il2p")
    assert event[2]["text"] == "test packet"


def test_inner_checks():
    il = il_frame(b"sample")
    assert packet.il2p_frame(il[:-4], require_fcs=False) == ax25(
        "TEST2", "TEST1", 3, 240, b"sample"
    )
    assert packet.il2p_frame(il[:-4], require_fcs=True) is None
    assert not list(packet.fx25_frames(fx_frame(b"sample", damage_fcs=True), 64, 16))
