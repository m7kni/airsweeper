"""Invented mains energy device links through the normal readers."""

import binascii

import numpy as np

from airsweeper.harvest import decode, parse
from airsweeper.synth.base import fm
from airsweeper.synth.scene import write_scene


def test_explicit_mains_harvest(tmp_path):
    # An independent 30-byte fixture. The low voltage octet is payload byte 26.
    data = bytearray(31)
    data[0] = 30
    data[26] = 0xFD ^ 0x65
    data[27] = 0x08 ^ 0x64
    check = binascii.crc_hqx(data, 0x1D0F) ^ 0xFFFF
    packet = bytes.fromhex("55555569817e96") + data + check.to_bytes(2, "big")
    bits = np.unpackbits(np.frombuffer(packet, dtype=np.uint8))
    rate = 640000
    indices = np.arange(int(len(bits) * rate * 417 / 32000000)) * 32000000 // (417 * rate)
    wave = fm(np.where(bits[indices], 38400.0, -38400.0), rate)
    iq = np.pad(wave, rate // 5)
    meta = write_scene(tmp_path, "burst", iq, 868000000, rate)
    requests = parse(["868000000:200000:mains-energy"])
    path = tmp_path / "burst.sigmf-meta"
    work = decode.Work(path, meta, requests, 0, False, tmp_path, True, raise_scan_errors=True)
    rows, errors, _, _ = decode.scan(work, None)
    assert not errors
    assert [
        (item["passed"], item["decoded"])
        for row in rows.values()
        for kind, item in row.output
        if kind == "messages"
    ] == [(True, {"frame_type": "short", "voltage_v": 230.1})]
