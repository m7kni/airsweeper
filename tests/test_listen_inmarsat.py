"""Invented Inmarsat-C frames at symbol energy 1 dB above complex noise density."""

import numpy as np
import pytest

from airsweeper import listen_space
from airsweeper.synth.base import rrc_taps, shape
from tests.test_listen import _tool

RATE = 12000
MODE = "inmarsat-c"


def _packet(body):
    # Choose two octets that make the plain and weighted sums vanish modulo 256.
    n = len(body)
    first = -sum((n - i) * byte for i, byte in enumerate(body)) % 256
    return body + bytes((first, (-sum(body) - first) % 256))


def _bulletin():
    return _packet(bytes.fromhex("7d01002a0806000000010200"))


def _egc(service=0x31, presentation=0):
    body = bytes((service, 0x20, 0, 3, 0, presentation, 0, 0, 0, 1)) + b"INVENTED"
    return _packet(bytes((0xB0, len(body) + 2)) + body)


def _wire(frame):
    # Fixture transmitter from the STD-C format, not the reader's decoder tables.
    octets = bytearray(frame.ljust(640, b"\0"))
    pn = 128
    for at in range(0, 640, 4):
        if pn & 1:
            for j in range(at, at + 4):
                octets[j] ^= 255
        pn = (pn >> 1) | (((pn & 0x8D).bit_count() % 2) << 7)
    bits = np.unpackbits(np.frombuffer(octets, dtype="u1"), bitorder="little")
    coded = []
    shift = 0
    for bit in bits.tolist():
        shift = (shift >> 1) | (bit << 6)
        coded.extend(2 * ((shift & tap).bit_count() % 2) - 1 for tap in (0o133, 0o171))
    rows = np.empty((64, 162), dtype=float)
    marker = np.unpackbits(np.frombuffer(bytes.fromhex("07eacdda4e2f28c2"), "u1"))
    rows[:, :2] = (2.0 * marker - 1)[:, None]
    for index, symbol in enumerate(coded):
        rows[(index % 64) * 23 % 64, 2 + index // 64] = symbol
    return rows.ravel()


def _iq(seed, frame):
    rng = np.random.default_rng(seed)
    sps = RATE // 1200
    pulse = rrc_taps(sps, 0.6, span=16)
    pulse /= np.linalg.norm(pulse)
    wire = np.r_[rng.choice((-1, 1), 419), _wire(frame), rng.choice((-1, 1), 317)]
    samples = np.pad(shape(wire, sps, pulse), (7, 0))
    t = np.arange(len(samples)) / RATE
    samples = samples * np.exp(2j * np.pi * (167 * t + 0.37 * t**2) + 1.1j * seed)
    # The pulse has unit energy. Each quadrature has variance N0/2.
    sigma = np.sqrt(0.5 * 10 ** (-1 / 10))
    noise = sigma * (rng.standard_normal(len(t)) + 1j * rng.standard_normal(len(t)))
    return (samples + noise).astype("c8")


def _satdump(tmp_path, monkeypatch, frames=b""):
    monkeypatch.setenv("PATH", str(tmp_path))
    _tool(
        tmp_path,
        "satdump",
        "import sys\nfrom pathlib import Path\n"
        "if sys.argv[2] == 'psk_demod':\n"
        "    Path('signal.soft').touch()\n"
        "else:\n"
        "    assert sys.argv[2] == 'inmarsat_stdc_decoder'\n"
        f"    Path('frames.frm').write_bytes({frames!r})\n",
    )


@pytest.mark.parametrize("seed", [2, 7, 19])
def test_weak_inmarsat_without_satdump_lock(tmp_path, monkeypatch, seed):
    _satdump(tmp_path, monkeypatch)
    rows = list(listen_space.read(_iq(seed, _bulletin() + _egc()), RATE, MODE))
    assert rows, "weak STD-C public broadcast was not recovered"
    assert [(check, row["variant"]) for _, check, row in rows] == [
        (None, "bulletin"),
        (None, "SafetyNET"),
    ]
    bulletin, egc = [row for _, _, row in rows]
    assert bulletin["frame"] == 42 and bulletin["services"] == 258
    assert egc["service"] == 0x31 and egc["priority"] == 1
    for _, _, row in rows:
        assert row["certainty"] == "measured" and row["wire_check"] == "Fletcher-16"
        assert not {"frame_hex", "address_hex", "text", "content", "payload"} & row.keys()
