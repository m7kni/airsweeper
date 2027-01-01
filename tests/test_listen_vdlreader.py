"""Invented VDL2 RF only. No external decoding programs."""

import numpy as np
from scipy import signal

from airsweeper import listen_fields, listen_vdlreader
from airsweeper.synth.vdlreader import RATE, burst

_DEST = bytes.fromhex("aaaaaaaa")
_SOURCE = bytes.fromhex("cccccccd")
_HEADER = _DEST + _SOURCE
_XID = _HEADER + bytes.fromhex("bf 82 80 0004 03 02 0000")
_PACKET = _HEADER + bytes.fromhex("62 10 07 32") + bytes(300)


def test_listen_packet_reader():
    samples = burst(_XID, _PACKET)
    shifted = samples * np.exp(2j * np.pi * 550 * np.arange(samples.size) / RATE)
    iq = signal.resample_poly(shifted, 4, 7).astype(np.complex64)
    events = listen_fields.packets(iq, 48000, "vdl2")
    (first, check, xid), (second, _, packet) = events
    assert 0 < first < second < len(iq) / 48000
    assert check and xid["type"] == "XID"
    assert xid["groups"] == [{"group": 128, "parameters": [3]}]
    assert xid["parties"] == [
        {"role": "sender", "scheme": "avlc", "value": "cccccccd"},
        {"role": "receiver", "scheme": "avlc", "value": "aaaaaaaa"},
    ]
    assert packet["type"] == "ISO 8208"
    assert packet["packet_type"] == "data" and packet["channel"] == 7
    assert packet["more"] and packet["ps"] == packet["pr"] == 1
    assert packet["receive_sequence"] == 3 and packet["send_sequence"] == 1


def test_address_extension():
    # ISO 13239: the low bit ends the whole AVLC address field, not each party.
    for index in range(8):
        broken = bytearray(_XID)
        broken[index] ^= 1
        assert not list(listen_vdlreader.read(burst(bytes(broken)), RATE))


def test_shortened_code_and_boundaries():
    # A burst spanning a processing boundary is owned once. A repeat is not lost.
    samples = burst(_XID, errors=1)
    iq = np.concatenate([np.zeros(2 * RATE - 220, np.complex64), samples, samples])
    first, second = listen_vdlreader.read(iq, RATE)
    assert first[0] < second[0] and first[2]["type"] == second[2]["type"] == "XID"


def test_no_unchecked_or_malformed_parties():
    rng = np.random.default_rng(0)
    for iq in (
        rng.standard_normal(RATE * 2, dtype=np.float32).view(np.complex64),
        burst(_XID, bad_fcs=True),
        burst(_XID, errors=4),
        burst(_XID)[:400],
        burst(bytes(8) + _XID[8:]),
        np.zeros(RATE, np.complex64),
    ):
        assert not list(listen_vdlreader.read(iq, RATE))


def test_framing_only():
    malformed = _XID[:-1]
    acars = _HEADER + bytes.fromhex("00 ff ff 01") + bytes(20)
    (_, _, link), (_, _, envelope) = listen_vdlreader.read(burst(malformed, acars), RATE)
    assert link["type"] == "AVLC" and not {"groups", "frame_hex"} & link.keys()
    assert envelope["type"] == "ACARS" and envelope["block_octets"] == 20
    assert not {"text", "frame_hex", "content", "position"}.intersection(envelope)
