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
    first = -sum((n + 1 - i) * byte for i, byte in enumerate(body)) % 256
    return body + bytes((first, (-sum(body) - first) % 256))


def _bulletin():
    return _packet(bytes.fromhex("7d01002a0806000000010200"))


def _egc(service=0x31, presentation=0, *, descriptor=0xB0, priority=1):
    address_length = {0x04: 7, 0x13: 6, 0x31: 4}[service]
    area = bytes(address_length - 1) + b"\x01"
    body = bytes((service, priority << 5, 0, 3, 0, presentation)) + area + b"INVENTED"
    return _packet(bytes((descriptor, len(body) + 2)) + body)


def _coastal_frame():
    short = _packet(b"\x25ABC")  # 6 octets in all.
    nested = _egc()  # Not a top-level EGC even though its own checksum passes.
    medium = _packet(bytes((0xA5, len(nested) + 2)) + nested)
    long = _packet(b"\xd1\x01\x02" + bytes(256))  # 258 octets after the descriptor.
    return (
        _bulletin()
        + short
        + medium
        + long
        + _egc(0x13, descriptor=0xB1)
        + _egc(0x13, descriptor=0xB2)
        + _egc(0x13, descriptor=0xB2, priority=2)
    )


def _wire(frame, *, step=23):
    # Fixture transmitter from the STD-C format, not the reader's decoder tables.
    octets = bytearray(frame.ljust(640, b"\0"))
    pn = 128
    for at in range(0, 640, 4):
        if pn & 1:
            for j in range(at, at + 4):
                octets[j] ^= 255
        pn = (pn >> 1) | (((pn & 0x1D).bit_count() % 2) << 7)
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
        rows[(index % 64) * step % 64, 2 + index // 64] = symbol
    return rows.ravel()


def _iq(seed, frame, *, wrong=False, prefix=419, repeat=1):
    rng = np.random.default_rng(seed)
    sps = RATE // 1200
    pulse = rrc_taps(sps, 0.6, span=16)
    pulse /= np.linalg.norm(pulse)
    # The wrong control has the same carrier and marker but a different row order.
    rows = _wire(frame, step=1 if wrong else 23)
    wire = np.r_[rng.choice((-1, 1), prefix), np.tile(rows, repeat), rng.choice((-1, 1), 317)]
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
    ((delay, check, row),) = rows
    assert delay == pytest.approx(419 / 1200 + 7 / RATE, abs=0.002)
    assert check is None and row["variant"] == "bulletin"
    assert row["frame"] == 42 and row["services"] == 258
    assert row["safetynet"] == [{"service": 0x31, "priority": 1}]
    assert row["certainty"] == "measured" and row["wire_check"] == "Fletcher-16"
    assert not {"frame_hex", "address_hex", "text", "content", "payload"} & row.keys()


def test_coastal_headers_after_checked_descriptors(tmp_path, monkeypatch):
    _satdump(tmp_path, monkeypatch)
    ((_, check, row),) = listen_space.read(_iq(7, _coastal_frame()), RATE, MODE)
    assert check is None and row["certainty"] == "measured"
    assert row["safetynet"] == [
        {"service": 0x13, "priority": 1},
        {"service": 0x13, "priority": 2},
    ], "checked coastal headers were not recovered at packet boundaries"


@pytest.mark.parametrize("case", ["noise", "wrong", "damaged", "interrupted"])
def test_unverified_inmarsat_has_no_public_fields(tmp_path, monkeypatch, case):
    monkeypatch.setenv("PATH", str(tmp_path))
    frame = _coastal_frame()
    if case == "noise":
        noise = np.random.default_rng(5).standard_normal(RATE * 20 * 2, dtype=np.float32)
        samples = noise.view("c8")
    elif case == "wrong":
        samples = _iq(7, frame, wrong=True)
    elif case == "interrupted":
        samples = _iq(7, frame)[: RATE * 8]
    else:
        corrupted = bytearray(frame)
        corrupted[4] ^= 0x04  # The damaged bulletin must not anchor even a valid EGC.
        samples = _iq(7, corrupted)
    assert not list(listen_space.read(samples, RATE, MODE))


@pytest.mark.parametrize(
    "case",
    [
        "padding",
        "fleet",
        "binary",
        "bad-egc",
        "bad-channel",
        "short",
        "short-coastal",
        "long-egc",
        "long-length",
    ],
)
def test_inmarsat_does_not_read_past_restricted_or_invalid_packet(tmp_path, monkeypatch, case):
    monkeypatch.setenv("PATH", str(tmp_path))
    if case == "padding":
        blocked = b"\x00"
    elif case == "fleet":
        body = bytes((2, 0, 0, 1, 0, 0)) + bytes(5) + b"INVENTED GROUP"
        blocked = _packet(bytes((0xB0, len(body) + 2)) + body)
    elif case == "binary":
        blocked = _egc(presentation=7)
    elif case == "bad-egc":
        egc = _egc()
        blocked = egc[:-1] + bytes((egc[-1] ^ 1,))
    elif case == "bad-channel":
        blocked = b"\x6c" + bytes(12)
    elif case == "short":
        blocked = _packet(bytes((0xB0, 9, 0x31, 0x20, 0, 3, 0, 0, 0)))
    elif case == "short-coastal":
        # A coastal B2 with room for only five of its six address octets.
        blocked = _packet(b"\xb2\x0d\x13\x20\x00\x03\x00\x00" + bytes(5))
    elif case == "long-egc":
        egc = _egc(0x13, descriptor=0xB2)
        blocked = _packet(b"\xf2\x00" + egc[1:-2])  # Not the supported medium header layout.
    else:
        blocked = b"\xd1\xff\xff"
    already_checked = _egc(0x04)
    frame = _bulletin() + already_checked + blocked + _egc()
    ((_, _, row),) = listen_space.read(_iq(2, frame), RATE, MODE)
    assert row["frame"] == 42 and row["safetynet"] == [{"service": 0x04, "priority": 1}]


def test_inmarsat_public_frames_across_a_window(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path))
    channel = _packet(b"\x6c" + bytes(10))
    frame = _bulletin() + channel + _egc() + _egc(0x04, descriptor=0xB1)
    rows = list(listen_space.read(_iq(19, frame, prefix=27001, repeat=2), RATE, MODE))
    expected = [{"service": 0x31, "priority": 1}, {"service": 0x04, "priority": 1}]
    assert [row["safetynet"] for _, _, row in rows] == [expected, expected]
    assert [delay for delay, _, _ in rows] == pytest.approx(
        [27001 / 1200, 27001 / 1200 + 8.64], abs=0.002
    )


def test_inmarsat_preserves_satdump_results(tmp_path, monkeypatch):
    packet = _bulletin()
    _satdump(tmp_path, monkeypatch, packet.ljust(640, b"\0"))
    # The built-in path could also read this input, but must not duplicate the
    # existing checked bulletin or change its window timing.
    samples = _iq(2, packet + _egc())
    ((delay, check, row),) = listen_space.read(samples, RATE, MODE)
    assert delay == 0 and check == "Fletcher-16"
    assert row == {
        "type": MODE,
        "variant": "bulletin",
        "network_version": 1,
        "frame": 42,
        "signalling_channels": 2,
        "satellite": 0,
        "station": 0,
        "services": 258,
        "frame_hex": packet.hex(),
        "timing": "window",
        "time_window_s": len(samples) / RATE,
    }


def test_weak_inmarsat_cli_saves_only_measured_public_fields(tmp_path, monkeypatch):
    import json
    import sqlite3
    from contextlib import closing

    from airsweeper import cli
    from airsweeper.synth.scene import write_scene

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PATH", str(tmp_path))
    samples = _iq(19, _coastal_frame()) / 4
    write_scene(tmp_path / "recordings", "example", samples, 600000000, RATE)
    folder = tmp_path / "output"
    db = folder / "listen.db"
    assert (
        cli.main(
            [
                "listen",
                "600",
                "--mode",
                MODE,
                "--data",
                str(tmp_path),
                "--out",
                str(folder),
                "--database",
                str(db),
                "--save-data",
            ]
        )
        == 0
    )
    with closing(sqlite3.connect(db)) as store:
        rows = store.execute("SELECT fields FROM observations WHERE protocol=?", (MODE,)).fetchall()
        assert store.execute("SELECT count(*) FROM messages").fetchone() == (0,)
    assert len(rows) == 1
    assert "INVENTED" not in rows[0][0]
    data = json.loads(rows[0][0])["decoded"]
    assert data["frame"] == 42 and data["certainty"] == "measured"
    assert data["safetynet"] == [{"service": 0x13, "priority": 1}, {"service": 0x13, "priority": 2}]
    assert not {"frame_hex", "address_hex", "text", "content", "payload"} & data.keys()
