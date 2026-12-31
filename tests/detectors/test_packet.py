"""Only generated packet radio. The enclosing code and the inner check fail independently."""

from __future__ import annotations

import numpy as np
import pytest
from scipy import signal

from airsweeper.channel import Channel
from airsweeper.detectors.base import Context
from airsweeper.detectors.packet import PacketRadio, fx25_frames, il2p_frame
from airsweeper.model import Candidate, Certainty, Span
from airsweeper.synth import generators
from airsweeper.synth.base import IQ
from airsweeper.synth.hdlc import ax25
from airsweeper.synth.packet import RATE, fx_frame, il_frame, modem
from tests.harness import assert_named, evidence


@pytest.mark.parametrize("key", ["il2p", "fx25"])
@pytest.mark.parametrize("seed", [1, 2])
def test_checked_packets(key: str, seed: int) -> None:
    observed = assert_named(key, Certainty.DECODED, detectors=["packet-fec"], seed=seed)
    hit = evidence(observed, key)
    assert hit and hit.content == () and set(hit.facts) == {"frames"}


@pytest.mark.parametrize("size", [0, 1, 61, 62, 239, 240, 511, 990])
@pytest.mark.parametrize("transparent", [True, False])
@pytest.mark.parametrize("baseline", [True, False])
def test_il2p_blocks(size: int, transparent: bool, baseline: bool) -> None:
    data = bytes(i % 251 for i in range(size))
    frame = il_frame(data, transparent=transparent, baseline=baseline)
    raw = ax25("TEST2", "TEST1", 3, 240, data)
    assert il2p_frame(frame, require_fcs=True) == raw
    assert il2p_frame(frame[:-1], require_fcs=True) is None
    if size:
        assert il2p_frame(frame[:-4], require_fcs=False) == raw
    assert il2p_frame(frame[:14], require_fcs=False) is None


def test_il2p_damage() -> None:
    frame = bytearray(il_frame(b"test packet"))
    frame[1] ^= 2
    frame[18] ^= 0x87
    frame[-1] ^= 4
    assert il2p_frame(bytes(frame), require_fcs=True) == ax25(
        "TEST2", "TEST1", 3, 240, b"test packet"
    )
    frame[-2] ^= 3
    assert il2p_frame(bytes(frame), require_fcs=True) is None
    frame[4] ^= 0x50
    assert il2p_frame(bytes(frame), require_fcs=False) is None


def test_fx25_damage() -> None:
    frame = bytearray(fx_frame(b"test packet"))
    raw = ax25("TEST1", "TEST2", 3, 240, b"test packet")
    assert list(fx25_frames(bytes(frame), 64, 16)) == [raw]
    assert not list(fx25_frames(bytes(frame[:-1]), 64, 16))
    for i in range(8):
        frame[i] ^= i + 1
    assert list(fx25_frames(bytes(frame), 64, 16)) == [raw]
    frame[8] ^= 0x35
    assert not list(fx25_frames(bytes(frame), 64, 16))
    assert not list(fx25_frames(fx_frame(b"test packet", damage_fcs=True), 64, 16))


def read(iq: IQ) -> list[str]:
    spans = (Span(0, len(iq) / RATE),)
    candidate = Candidate(0, -7500, 7500, 0, 20, -30, 1, spans)
    channel = Channel(candidate, RATE, iq, spans, 0.0001)
    return [hit.type for hit in PacketRadio().examine(channel, Context(0, RATE, channel.seconds))]


@pytest.mark.parametrize("key", ["il2p", "fx25"])
def test_controls(key: str) -> None:
    rng = np.random.default_rng(18)
    iq = generators()[key].make(rng, 1)
    assert read(iq) == [key]
    assert read(iq.conj()) == [key]
    noise = (rng.normal(size=iq.size) + 1j * rng.normal(size=iq.size)).astype(np.complex64)
    assert not read(noise)
    assert not read(rng.permutation(iq))
    shifted = iq * np.exp(2j * np.pi * 18000 * np.arange(iq.size) / RATE)
    cut = signal.fftconvolve(shifted, signal.firwin(151, 7500, fs=RATE), mode="same")
    assert not read((cut + noise * 0.02).astype(np.complex64))


@pytest.mark.parametrize("mode", ["c4", "afsk", "bpsk", "qpsk", "1200", "2400", "4800", "9600"])
def test_other_modems(mode: str) -> None:
    assert read(modem(mode, damaged=mode != "c4")) == ["il2p"]
