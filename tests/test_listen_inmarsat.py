"""Invented Inmarsat-C frames at symbol energy 1 dB above complex noise density."""

import numpy as np
import pytest

from airsweeper import listen_inmarsat, listen_space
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


def _iq(seed, frame, *, wrong=False, prefix=419, repeat=1, suffix=317):
    rng = np.random.default_rng(seed)
    sps = RATE // 1200
    pulse = rrc_taps(sps, 0.6, span=16)
    pulse /= np.linalg.norm(pulse)
    # The wrong control has the same carrier and marker but a different row order.
    rows = _wire(frame, step=1 if wrong else 23)
    wire = np.r_[rng.choice((-1, 1), prefix), np.tile(rows, repeat), rng.choice((-1, 1), suffix)]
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
    ((delay, check, bulletin), (_, _, egc)) = rows
    assert delay == pytest.approx(419 / 1200 + 7 / RATE, abs=0.002)
    assert check == "Fletcher-16" and bulletin["variant"] == "bulletin"
    assert bulletin["frame"] == 42 and bulletin["services"] == 258
    assert bulletin["les_id"] == 0 and bulletin["frame_hex"] == _bulletin().hex()
    assert bulletin["safetynet"][0]["text"] == "INVENTED"
    assert egc["variant"] == "SafetyNET"
    assert egc["service"] == 0x31 and egc["priority"] == 1
    assert egc["text"] == "INVENTED"
    assert egc["shape"] == "navarea-metarea"
    assert egc["area"]["geometry"]["area_number"] == 0
    assert egc["frame_hex"] == _egc().hex()
    assert egc["sequence"] == 3 and egc["repetition"] == 0 and egc["packet_number"] == 0


def test_coastal_headers_after_checked_descriptors(tmp_path, monkeypatch):
    _satdump(tmp_path, monkeypatch)
    rows = list(listen_space.read(_iq(7, _coastal_frame()), RATE, MODE))
    bulletin = next(row for _, _, row in rows if row["variant"] == "bulletin")
    assert [(entry["service"], entry["priority"]) for entry in bulletin["safetynet"]] == [
        (0x13, 1),
        (0x13, 2),
    ], "checked coastal headers were not recovered at packet boundaries"
    egc = [row for _, _, row in rows if row["variant"] == "SafetyNET"]
    assert [row["text"] for row in egc] == ["INVENTEDINVENTED", "INVENTED"]
    assert all(row["shape"] == "coastal" for row in egc)
    assert egc[0]["frame_hex"] == (
        _egc(0x13, descriptor=0xB1).hex() + _egc(0x13, descriptor=0xB2).hex()
    )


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
def test_inmarsat_walks_checked_packets(tmp_path, monkeypatch, case):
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
        blocked = _packet(b"\xf2\x00" + egc[1:-2])
    else:
        blocked = b"\xd1\xff\xff"
    already_checked = _egc(0x04)
    frame = _bulletin() + already_checked + blocked + _egc(0x31)
    rows = list(listen_space.read(_iq(2, frame), RATE, MODE))
    assert rows[0][2]["variant"] == "bulletin" and rows[0][2]["frame"] == 42
    egc = [row for _, _, row in rows if row["variant"] in ("SafetyNET", "FleetNET", "egc")]
    services = [row["service"] for row in egc]
    if case in ("padding", "long-length"):
        assert services == [0x04]
    elif case == "fleet":
        assert services == [0x04, 0x02, 0x31]
        assert egc[1]["text"] == "INVENTED GROUP"
    elif case == "binary":
        assert services == [0x04, 0x31, 0x31]
        assert egc[1]["presentation"] == 7 and "text" not in egc[1]
        assert egc[1]["payload_hex"] == b"INVENTED".hex()
    elif case == "long-egc":
        assert services == [0x04, 0x13, 0x31]
        assert egc[1]["header_size"] == 3 and egc[1]["text"] == "INVENTED"
    else:
        assert services == [0x04, 0x31]
        assert egc[-1]["text"] == "INVENTED"


def test_inmarsat_public_frames_across_a_window(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path))
    channel = _packet(b"\x6c" + bytes(10))
    frame = _bulletin() + channel + _egc() + _egc(0x04)
    rows = list(listen_space.read(_iq(19, frame, prefix=27001, repeat=2), RATE, MODE))
    first_at = 27001 / 1200
    first_frame = [row for delay, _, row in rows if abs(delay - first_at) < 1]
    second_frame = [row for delay, _, row in rows if abs(delay - first_at - 8.64) < 1]
    expected = [{"service": 0x31, "priority": 1}, {"service": 0x04, "priority": 1}]
    assert [
        {"service": row["service"], "priority": row["priority"]}
        for row in first_frame
        if row["variant"] == "SafetyNET"
    ] == expected
    assert [
        {"service": row["service"], "priority": row["priority"]}
        for row in second_frame
        if row["variant"] == "SafetyNET"
    ] == expected
    assert [delay for delay, _, row in rows if row["variant"] == "bulletin"] == pytest.approx(
        [27001 / 1200, 27001 / 1200 + 8.64], abs=0.002
    )


def test_inmarsat_preserves_satdump_results(tmp_path, monkeypatch):
    packet = _bulletin()
    _satdump(tmp_path, monkeypatch, packet.ljust(640, b"\0"))
    samples = _iq(2, packet + _egc())
    ((delay, check, row),) = listen_space.read(samples, RATE, MODE)
    assert delay == 0 and check == "Fletcher-16"
    assert row["type"] == MODE and row["variant"] == "bulletin"
    assert row["frame"] == 42 and row["services"] == 258
    assert row["frame_hex"] == packet.hex() and row["safetynet"] == []
    assert row["timing"] == "window" and row["time_window_s"] == len(samples) / RATE
    assert "duration_s" not in row


def test_satdump_uncertainty_window_survives_packet_events(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from airsweeper.harvest.events import packet_events
    from airsweeper.sigmf import Meta

    packet = _bulletin()
    _satdump(tmp_path, monkeypatch, packet.ljust(640, b"\0"))
    samples = _iq(2, packet + _egc(), repeat=7)
    rows = list(listen_space.read(samples, RATE, MODE))
    assert rows
    meta = Meta("generated", "cf32_le", RATE, 1_542_000_000, 0, "2000-01-01T00:00:00Z", "gen")
    channel = SimpleNamespace(
        times=[SimpleNamespace(start=0)],
        candidate=SimpleNamespace(centre_hz=1_542_000_000, width_hz=4_000),
        seconds=len(samples) / RATE,
    )
    events = packet_events(meta, channel, f"packet-{MODE}", True, rows)
    assert events
    duration = events[0][1]["duration_s"]
    assert duration == pytest.approx(len(samples) / RATE, abs=0.01)
    assert duration > 30


def test_weak_inmarsat_cli_saves_checked_fields_and_frames(tmp_path, monkeypatch):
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
        rows = store.execute(
            "SELECT fields, raw, text FROM messages WHERE protocol=? ORDER BY rowid", (MODE,)
        ).fetchall()
        assert store.execute("SELECT count(*) FROM observations").fetchone() == (0,)
    assert len(rows) == 3
    decoded = [json.loads(fields)["decoded"] for fields, _, _ in rows]
    bulletin = next(row for row in decoded if row["variant"] == "bulletin")
    assert bulletin["frame"] == 42 and bulletin["frame_hex"] == _bulletin().hex()
    assert rows[0][1] == bytes.fromhex(bulletin["frame_hex"])
    egc = [row for row in decoded if row["variant"] == "SafetyNET"]
    assert [row["text"] for row in egc] == ["INVENTEDINVENTED", "INVENTED"]
    assert all(row["shape"] == "coastal" and row["frame_hex"] for row in egc)
    assert any(text == "INVENTEDINVENTED" for _, _, text in rows)


def _egc_packet(
    service,
    address,
    text=b"INVENTED",
    *,
    descriptor=0xB0,
    priority=1,
    repetition=0,
    sequence=3,
    packet_number=0,
    continuation=False,
    presentation=0,
):
    flags = (0x80 if continuation else 0) | (priority << 5) | (repetition & 0x1F)
    body = (
        bytes((service, flags))
        + sequence.to_bytes(2, "big")
        + bytes((packet_number, presentation))
        + address
        + text
    )
    return _packet(bytes((descriptor, len(body) + 2)) + body)


def test_safetynet_areas_and_repetition_fields():
    frame = bytearray(_bulletin())
    # A station/LES identity in the bulletin's TDM descriptor.
    frame[7] = 0x40 | 7
    # Recompute the bulletin checksum after setting satellite=1, station=7.
    body = bytes(frame[:12])
    first = -sum((13 - i) * byte for i, byte in enumerate(body)) % 256
    frame = bytes(body + bytes((first, (-sum(body) - first) % 256)))
    rectangular = _egc_packet(
        0x04,
        bytes((0x04, 0x3C, 0x0A, 0x9E, 0x19, 0, 0)),
        b"RECT WARNING",
        repetition=5,
        sequence=12,
        packet_number=1,
    )
    circular = _egc_packet(0x14, bytes((0x14, 0x0E, 0x42, 0x81, 0x2C, 0, 0)), b"CIRCLE DISTRESS")
    navarea = _egc_packet(0x31, bytes((0x31, 12, 0, 0)), b"NAVAREA XII")
    coastal = _egc_packet(0x13, bytes((0x13, 2, ord("C"), ord("A"), 0, 0)), b"COASTAL")
    full = frame + rectangular + circular + navarea + coastal
    rows = list(listen_space.signalling(full.ljust(640, b"\0"), "inmarsat-c"))
    by_text = {row["text"]: row for row in rows if "text" in row}
    rect = by_text["RECT WARNING"]
    assert rect["les_id"] == 7 and rect["satellite"] == 1
    assert rect["repetition"] == 5 and rect["sequence"] == 12 and rect["packet_number"] == 1
    assert rect["shape"] == "rectangular"
    assert rect["area"]["geometry"] == {
        "sw_corner": {"lat_deg": 60, "lon_deg": -10},
        "north_extent_deg": 30,
        "east_extent_deg": 25,
        "lat_hemisphere": "N",
        "lon_hemisphere": "W",
    }
    assert (rect["latitude"], rect["longitude"]) == (75.0, 2.5)
    circ = by_text["CIRCLE DISTRESS"]
    assert circ["shape"] == "circular"
    assert circ["area"]["geometry"] == {
        "center": {"lat_deg": 14, "lon_deg": -66},
        "radius_nm": 300,
        "lat_hemisphere": "N",
        "lon_hemisphere": "W",
    }
    nav = by_text["NAVAREA XII"]
    assert nav["shape"] == "navarea-metarea"
    assert nav["area"]["geometry"]["area_roman"] == "XII"
    assert nav["area"]["geometry"]["coordinator"] == "United States of America (West)"
    coast = by_text["COASTAL"]
    assert coast["shape"] == "coastal"
    assert coast["area"]["geometry"]["area_number"] == 2
    assert coast["area"]["geometry"]["coastal_area"] == "C"
    assert coast["area"]["geometry"]["subject"] == "navigational-warnings"


def test_egc_multipart_and_ita2():
    first = _egc_packet(
        0x31, bytes((0x31, 12, 0, 0)), b"PART ONE ", sequence=20, packet_number=1, continuation=True
    )
    second = _egc_packet(
        0x31, bytes((0x31, 12, 0, 0)), b"PART TWO", sequence=20, packet_number=2, continuation=False
    )
    ita2 = _egc_packet(
        0x31,
        bytes((0x31, 12, 0, 0)),
        bytes((0x14, 0x01, 0x12, 0x12, 0x18)),
        presentation=6,
        sequence=21,
    )
    frame = _bulletin() + first + second + ita2
    rows = list(listen_space.signalling(frame.ljust(640, b"\0"), "inmarsat-c"))
    egc = [row for row in rows if row["variant"] == "SafetyNET"]
    assert [row["text"] for row in egc] == ["PART ONE PART TWO", "HELLO"]
    assert egc[0]["packet_numbers"] == [1, 2]
    assert egc[0]["frame_hex"] == (first + second).hex()
    assert egc[1]["text_encoding"] == "ita2"
    assert all(
        "incomplete" not in row and "payload_state" not in row and "payload_reason" not in row
        for row in egc
    )


@pytest.mark.parametrize(
    ("descriptor", "continuation", "text"),
    [(0xB1, False, "B1 FRAGMENT"), (0xB0, True, "CONTINUED")],
)
def test_incomplete_egc_fragment_is_retained_by_signalling(descriptor, continuation, text):
    fragment = _egc_packet(
        0x31,
        bytes((0x31, 12, 0, 0)),
        text.encode(),
        descriptor=descriptor,
        sequence=20,
        packet_number=1,
        continuation=continuation,
    )
    rows = list(listen_space.signalling((_bulletin() + fragment).ljust(640, b"\0"), "inmarsat-c"))
    egc = [row for row in rows if row["variant"] == "SafetyNET"]
    assert len(egc) == 1
    row = egc[0]
    assert row["descriptor"] == f"0x{descriptor:02X}"
    assert row["text"] == text
    assert row["frame_hex"] == fragment.hex()
    assert row["continuation"] is continuation
    assert row["incomplete"] is True
    assert row["payload_state"] == "incomplete"
    assert row["payload_reason"]


@pytest.mark.parametrize(
    ("descriptor", "continuation", "text"),
    [(0xB1, False, "B1 FRAGMENT"), (0xB0, True, "CONTINUED")],
)
def test_incomplete_egc_fragment_is_retained_by_native_read(descriptor, continuation, text):
    fragment = _egc_packet(
        0x31,
        bytes((0x31, 12, 0, 0)),
        text.encode(),
        descriptor=descriptor,
        sequence=20,
        packet_number=1,
        continuation=continuation,
    )
    rows = list(listen_inmarsat.read(_iq(2, _bulletin() + fragment), RATE))
    assert len(rows) == 2
    (_, bulletin_check, bulletin), (delay, check, row) = rows
    assert bulletin_check == check == "Fletcher-16"
    assert bulletin["variant"] == "bulletin"
    assert delay == pytest.approx(419 / 1200 + 7 / RATE, abs=0.002)
    assert row["descriptor"] == f"0x{descriptor:02X}"
    assert row["text"] == text
    assert row["frame_hex"] == fragment.hex()
    assert row["continuation"] is continuation
    assert row["incomplete"] is True
    assert row["payload_state"] == "incomplete"
    assert row["payload_reason"]


def test_satdump_incomplete_egc_fragment_is_retained(tmp_path, monkeypatch):
    fragment = _egc_packet(
        0x31,
        bytes((0x31, 12, 0, 0)),
        b"SATDUMP B1",
        descriptor=0xB1,
        sequence=20,
        packet_number=1,
    )
    frame = (_bulletin() + fragment).ljust(640, b"\0")
    _satdump(tmp_path, monkeypatch, frame)
    rows = list(listen_space.read(_iq(2, _bulletin()), RATE, MODE))
    assert len(rows) == 2
    (_, _, bulletin), (_, check, row) = rows
    assert bulletin["variant"] == "bulletin"
    assert check == "Fletcher-16"
    assert row["variant"] == "SafetyNET"
    assert row["text"] == "SATDUMP B1"
    assert row["frame_hex"] == fragment.hex()
    assert row["incomplete"] is True
    assert row["payload_state"] == "incomplete"
    assert row["payload_reason"]


def _egc_rows(frame, path):
    if path == "signalling":
        rows = list(listen_space.signalling(frame.ljust(640, b"\0"), "inmarsat-c"))
    else:
        rows = [row for _, _, row in listen_inmarsat.read(_iq(2, frame), RATE)]
    return [row for row in rows if row["variant"] in ("SafetyNET", "FleetNET", "system", "egc")]


@pytest.mark.parametrize("path", ["signalling", "native"])
def test_egc_missing_intermediate_packet_is_incomplete(path):
    first = _egc_packet(
        0x31,
        bytes((0x31, 12, 0, 0)),
        b"FIRST ",
        sequence=20,
        packet_number=1,
        continuation=True,
    )
    middle = _egc_packet(
        0x31,
        bytes((0x31, 12, 0, 0)),
        b"MIDDLE ",
        sequence=20,
        packet_number=2,
        continuation=True,
    )
    last = _egc_packet(
        0x31,
        bytes((0x31, 12, 0, 0)),
        b"LAST",
        sequence=20,
        packet_number=3,
        continuation=False,
    )
    (row,) = _egc_rows(_bulletin() + first + last, path)
    assert row["text"] == "FIRST LAST"
    assert row["packet_numbers"] == [1, 3]
    assert row["frame_hex"] == (first + last).hex()
    assert row["incomplete"] is True
    assert row["payload_state"] == "incomplete"
    assert row["payload_reason"] == "missing EGC packet"

    (complete,) = _egc_rows(_bulletin() + first + middle + last, "signalling")
    assert complete["text"] == "FIRST MIDDLE LAST"
    assert complete["packet_numbers"] == [1, 2, 3]
    assert complete["frame_hex"] == (first + middle + last).hex()
    assert "incomplete" not in complete
    assert "payload_state" not in complete
    assert "payload_reason" not in complete


@pytest.mark.parametrize("path", ["signalling", "native"])
def test_egc_b2_without_b1_is_incomplete(path):
    address = bytes((0x13, 2, ord("C"), ord("A"), 0, 0))
    b1 = _egc_packet(0x13, address, b"FIRST HALF", descriptor=0xB1, sequence=30, packet_number=0)
    b2 = _egc_packet(0x13, address, b"SECOND HALF", descriptor=0xB2, sequence=30, packet_number=0)
    (row,) = _egc_rows(_bulletin() + b2, path)
    assert row["descriptor"] == "0xB2"
    assert row["text"] == "SECOND HALF"
    assert row["frame_hex"] == b2.hex()
    assert row["incomplete"] is True
    assert row["payload_state"] == "incomplete"
    assert row["payload_reason"] == "missing EGC fragment"

    (complete,) = _egc_rows(_bulletin() + b1 + b2, "signalling")
    assert complete["text"] == "FIRST HALFSECOND HALF"
    assert complete["packet_numbers"] == [0]
    assert complete["frame_hex"] == (b1 + b2).hex()
    assert "incomplete" not in complete
    assert "payload_state" not in complete
    assert "payload_reason" not in complete


def test_inmarsat_non_egc_packets():
    def medium(descriptor, body):
        return _packet(bytes((descriptor, len(body) + 2)) + body)

    signalling_channel = _packet(b"\x6c\x81\x27\x48" + bytes((0, 0, 0, 0, 0, 0, 0)))
    announcement = medium(
        0x81,
        bytes((0x12, 0x34, 0x56, 0x44, 0x20, 0xD0, 0x20, 7))
        + bytes((0x01, 0x02, 0x03, 0x04, 0x00, 0x00, 0x01, 0x02)),
    )
    login = medium(
        0x92,
        bytes((0x12, 0x34, 0x56, 0x20, 0xD0, 0x77, 1))
        + bytes((0x44, 0x01, 0x40, 0x20, 0x20, 0xD0)),
    )
    poll = medium(0xA3, bytes((0xC1, 0x24, 0xBB, 0x44)) + bytes(7) + b"POLL TEXT" + bytes(14))
    message = medium(0xAA, bytes((0x44, 7, 3)) + b"HELLO MESSAGE")
    les_list = medium(
        0xAB,
        bytes((0x05, 1)) + bytes((0x44, 0x01, 0x40, 0x20, 0x20, 0xD0)),
    )
    frame = _bulletin() + signalling_channel + announcement + login + poll + message + les_list
    rows = list(listen_space.signalling(frame.ljust(640, b"\0"), "inmarsat-c"))
    variants = {row["variant"]: row for row in rows}
    assert variants["signalling-channel"]["uplink_mhz"] == 1636.64
    assert len(variants["signalling-channel"]["tdm_slots"]) == 28
    assert variants["announcement"]["logical_channel"] == 7
    assert variants["announcement"]["downlink_mhz"] == 1531.5
    assert variants["login-ack"]["downlink_mhz"] == 1531.5
    assert variants["login-ack"]["station_count"] == 1
    assert variants["login-ack"]["stations"][0]["les"] == 104
    assert variants["individual-poll"]["text"] == "POLL TEXT"
    assert variants["message"]["text"] == "HELLO MESSAGE"
    assert variants["les-list"]["station_count"] == 1
    assert all(row["frame_hex"] for row in rows if row["variant"] != "bulletin")


def test_egc_multipacket_continues_across_frames():
    from airsweeper.listen_inmarsat import StdcParser, _public

    first = _egc_packet(
        0x31, bytes((0x31, 12, 0, 0)), b"PART ONE ", sequence=20, packet_number=1, continuation=True
    )
    second = _egc_packet(
        0x31, bytes((0x31, 12, 0, 0)), b"PART TWO", sequence=20, packet_number=2, continuation=False
    )
    parser = StdcParser()
    frame1 = (_bulletin() + first).ljust(640, b"\0")
    frame2 = second.ljust(640, b"\0")
    rows1 = _public(frame1, parser)
    assert rows1 and rows1[0]["variant"] == "bulletin"
    rows2 = _public(frame2, parser)
    assert rows2 and rows2[0]["variant"] == "SafetyNET"
    assert rows2[0]["text"] == "PART ONE PART TWO"
    assert rows2[0]["packet_numbers"] == [1, 2]
    assert rows2[0]["frame_hex"] == (first + second).hex()


def _iq_with_frame_at(seed, frame, *, at_s=10.0, seconds=20.0):
    prefix = round(at_s * 1200)
    suffix = round(seconds * 1200) - prefix - 64 * 162
    assert suffix >= 0
    return _iq(seed, frame, prefix=prefix, suffix=suffix)


def _iq_frames(seed, frames, *, prefix=419):
    rng = np.random.default_rng(seed)
    sps = RATE // 1200
    pulse = rrc_taps(sps, 0.6, span=16)
    pulse /= np.linalg.norm(pulse)
    rows = np.concatenate([_wire(frame) for frame in frames])
    wire = np.r_[rng.choice((-1, 1), prefix), rows, rng.choice((-1, 1), 317)]
    samples = np.pad(shape(wire, sps, pulse), (7, 0))
    t = np.arange(len(samples)) / RATE
    samples = samples * np.exp(2j * np.pi * (167 * t + 0.37 * t**2) + 1.1j * seed)
    sigma = np.sqrt(0.5 * 10 ** (-1 / 10))
    noise = sigma * (rng.standard_normal(len(t)) + 1j * rng.standard_normal(len(t)))
    return (samples + noise).astype("c8")


def _announcement(
    logical_channel=7,
    count=2,
    presentation=0,
    *,
    mes_id=b"\x12\x34\x56",
    sat_les=0x44,
    service=0,
    reference=1,
):
    body = (
        mes_id
        + bytes((sat_les, 0x20, 0xD0, service << 4, logical_channel))
        + reference.to_bytes(3, "big")
        + bytes((0, presentation, count, 1))
    )
    return _packet(bytes((0x81, len(body) + 2)) + body)


def _message(logical_channel, sequence, payload, *, sat_les=0x44):
    body = bytes((sat_les, logical_channel, sequence)) + payload
    return _packet(bytes((0xAA, len(body) + 2)) + body)


def _logical_clear(logical_channel, *, mes_id=b"\x12\x34\x56", sat_les=0x44):
    body = mes_id + bytes((sat_les, logical_channel))
    return _packet(bytes((0x27,)) + body)


def test_single_ship_message_joins_across_frames_and_links_announcement():
    first = (_bulletin() + _announcement() + _message(7, 0, b"PART ONE ")).ljust(640, b"\0")
    second = _message(7, 1, b"PART TWO").ljust(640, b"\0")
    rows = list(listen_space.signalling(first + second, "inmarsat-c"))
    messages = [row for row in rows if row["variant"] == "message"]
    assert len(messages) == 1
    row = messages[0]
    assert row["text"] == "PART ONE PART TWO"
    assert row["packet_numbers"] == [0, 1]
    assert row["mes_id_hex"] == "123456"
    assert row["announcement"]["message_reference_number"] == 1
    assert row["parties"] == [
        {"role": "receiver", "scheme": "inmarsat-mes", "value": "123456"},
        {"role": "sender", "scheme": "inmarsat-les", "value": "1:4"},
    ]
    assert "incomplete" not in row
    assert row["frame_hex"] == (_message(7, 0, b"PART ONE ") + _message(7, 1, b"PART TWO")).hex()


@pytest.mark.parametrize(
    ("first", "second"),
    [
        ({"mes_id": b"\x12\x34\x56"}, {"mes_id": b"\x65\x43\x21"}),
        ({"reference": 1}, {"reference": 2}),
    ],
    ids=["recipient", "message-reference"],
)
def test_single_ship_changed_announcement_flushes_previous_message(first, second):
    from airsweeper.listen_inmarsat import StdcParser

    parser = StdcParser()
    start = (_bulletin() + _announcement(count=2, **first) + _message(7, 0, b"OLD ")).ljust(
        640, b"\0"
    )
    changed = (_announcement(count=2, **second) + _message(7, 1, b"NEW")).ljust(640, b"\0")
    rows = [*parser.parse_frame(start), *parser.parse_frame(changed), *parser.flush()]
    messages = [row for row in rows if row["variant"] == "message"]
    assert len(messages) == 2
    old, new = messages
    assert old["text"] == "OLD "
    assert old["mes_id_hex"] == first.get("mes_id", b"\x12\x34\x56").hex().upper()
    assert old["message_reference_number"] == first.get("reference", 1)
    assert old["packet_numbers"] == [0]
    assert old["incomplete"] is True
    assert old["payload_state"] == "incomplete"
    assert old["payload_reason"] == "announcement changed"
    assert new["text"] == "NEW"
    assert new["mes_id_hex"] == second.get("mes_id", b"\x12\x34\x56").hex().upper()
    assert new["message_reference_number"] == second.get("reference", 1)
    assert new["packet_numbers"] == [1]
    assert new["payload_reason"] == "missing message packet"


def test_single_ship_late_announcement_completes_buffered_message():
    from airsweeper.listen_inmarsat import StdcParser

    parser = StdcParser()
    packets = (_bulletin() + _message(7, 0, b"ONE ") + _message(7, 1, b"TWO")).ljust(640, b"\0")
    late = _announcement(count=2).ljust(640, b"\0")
    changed = _announcement(count=2, reference=2).ljust(640, b"\0")
    rows = [
        *parser.parse_frame(packets),
        *parser.parse_frame(late),
        *parser.parse_frame(changed),
        *parser.flush(),
    ]
    messages = [row for row in rows if row["variant"] == "message"]
    assert len(messages) == 1
    message = messages[0]
    assert message["text"] == "ONE TWO"
    assert message["packet_numbers"] == [0, 1]
    assert message["mes_id_hex"] == "123456"
    assert message["message_reference_number"] == 1
    assert "incomplete" not in message
    assert "payload_state" not in message
    assert "payload_reason" not in message


def test_single_ship_repeated_announcement_keeps_joining_message():
    from airsweeper.listen_inmarsat import StdcParser

    parser = StdcParser()
    start = (_bulletin() + _announcement(count=2) + _message(7, 0, b"OLD ")).ljust(640, b"\0")
    repeat = (_announcement(count=2) + _message(7, 1, b"NEW")).ljust(640, b"\0")
    rows = [*parser.parse_frame(start), *parser.parse_frame(repeat), *parser.flush()]
    messages = [row for row in rows if row["variant"] == "message"]
    assert len(messages) == 1
    assert messages[0]["text"] == "OLD NEW"
    assert messages[0]["packet_numbers"] == [0, 1]
    assert "incomplete" not in messages[0]


def test_single_ship_logical_clear_flushes_assembly_and_announcement():
    from airsweeper.listen_inmarsat import StdcParser

    parser = StdcParser()
    start = (_bulletin() + _announcement(count=2) + _message(7, 0, b"OLD ")).ljust(640, b"\0")
    cleared = _logical_clear(7).ljust(640, b"\0")
    after = _message(7, 1, b"NEW").ljust(640, b"\0")
    rows = [
        *parser.parse_frame(start),
        *parser.parse_frame(cleared),
        *parser.parse_frame(after),
        *parser.flush(),
    ]
    clear_rows = [row for row in rows if row["variant"] == "logical-channel-clear"]
    assert len(clear_rows) == 1
    messages = [row for row in rows if row["variant"] == "message"]
    assert len(messages) == 2
    old, new = messages
    assert old["text"] == "OLD "
    assert old["packet_numbers"] == [0]
    assert old["mes_id_hex"] == "123456"
    assert old["incomplete"] is True
    assert old["payload_state"] == "incomplete"
    assert old["payload_reason"] == "logical channel cleared"
    assert new["text"] == "NEW"
    assert new["packet_numbers"] == [1]
    assert "mes_id_hex" not in new
    assert "announcement" not in new
    assert "parties" not in new


def test_single_ship_unannounced_dollar_text_is_not_binary():
    from airsweeper.listen_inmarsat import StdcParser

    parser = StdcParser()
    frame = (_bulletin() + _message(7, 0, b"PRICE $100")).ljust(640, b"\0")
    rows = [*parser.parse_frame(frame), *parser.flush()]
    message = next(row for row in rows if row["variant"] == "message")
    assert message["text"] == "PRICE $100"
    assert message["presentation"] == 0
    assert "binary" not in message
    assert message["incomplete"] is True
    assert message["payload_state"] == "incomplete"
    assert message["payload_reason"] == "missing announcement"


def test_single_ship_unannounced_suffix_is_incomplete():
    from airsweeper.listen_inmarsat import StdcParser

    parser = StdcParser()
    frame = (_bulletin() + _message(7, 5, b"LATE PART")).ljust(640, b"\0")
    rows = [*parser.parse_frame(frame), *parser.flush()]
    message = next(row for row in rows if row["variant"] == "message")
    assert message["text"] == "LATE PART"
    assert message["packet_numbers"] == [5]
    assert message["incomplete"] is True
    assert message["payload_state"] == "incomplete"
    assert message["payload_reason"] == "missing message packet"


def test_single_ship_identical_retransmission_keeps_pending_message():
    from airsweeper.listen_inmarsat import StdcParser

    parser = StdcParser()
    first = (
        _bulletin() + _announcement(count=3) + _message(7, 0, b"ONE ") + _message(7, 1, b"TWO ")
    ).ljust(640, b"\0")
    retransmit = _message(7, 1, b"TWO ").ljust(640, b"\0")
    last = _message(7, 2, b"THREE").ljust(640, b"\0")
    rows = [
        *parser.parse_frame(first),
        *parser.parse_frame(retransmit),
        *parser.parse_frame(last),
        *parser.flush(),
    ]
    messages = [row for row in rows if row["variant"] == "message"]
    assert len(messages) == 1
    message = messages[0]
    assert message["text"] == "ONE TWO THREE"
    assert message["packet_numbers"] == [0, 1, 2]
    assert "incomplete" not in message
    assert (
        message["frame_hex"]
        == (_message(7, 0, b"ONE ") + _message(7, 1, b"TWO ") + _message(7, 2, b"THREE")).hex()
    )


def test_single_ship_changed_retransmission_starts_new_message():
    from airsweeper.listen_inmarsat import StdcParser

    parser = StdcParser()
    first = (
        _bulletin() + _announcement(count=3) + _message(7, 0, b"ONE ") + _message(7, 1, b"TWO ")
    ).ljust(640, b"\0")
    changed = _message(7, 1, b"TWO?").ljust(640, b"\0")
    rows = [
        *parser.parse_frame(first),
        *parser.parse_frame(changed),
        *parser.flush(),
    ]
    messages = [row for row in rows if row["variant"] == "message"]
    assert len(messages) == 2
    old, new = messages
    assert old["text"] == "ONE TWO "
    assert old["packet_numbers"] == [0, 1]
    assert old["incomplete"] is True
    assert old["payload_reason"] == "new message on logical channel"
    assert new["text"] == "TWO?"
    assert new["packet_numbers"] == [1]
    assert new["incomplete"] is True
    assert new["payload_reason"] == "missing message packet"
    assert "mes_id_hex" not in new
    assert "announcement" not in new
    assert "parties" not in new


def test_single_ship_completed_message_retires_announcement():
    from airsweeper.listen_inmarsat import StdcParser

    parser = StdcParser()
    first = (_bulletin() + _announcement(count=1) + _message(7, 0, b"FIRST")).ljust(640, b"\0")
    second = _message(7, 0, b"SECOND").ljust(640, b"\0")
    rows = [*parser.parse_frame(first), *parser.parse_frame(second), *parser.flush()]
    messages = [row for row in rows if row["variant"] == "message"]
    assert len(messages) == 2
    one, two = messages
    assert one["text"] == "FIRST"
    assert one["mes_id_hex"] == "123456"
    assert one["message_reference_number"] == 1
    assert "incomplete" not in one
    assert two["text"] == "SECOND"
    assert two["packet_numbers"] == [0]
    assert two["incomplete"] is True
    assert two["payload_state"] == "incomplete"
    assert two["payload_reason"] == "missing announcement"
    assert "mes_id_hex" not in two
    assert "message_reference_number" not in two
    assert "announcement" not in two
    assert "parties" not in two


def test_single_ship_completed_message_ignores_duplicate_retransmit_and_repeat_announcement():
    from airsweeper.listen_inmarsat import StdcParser

    parser = StdcParser()
    first = (_bulletin() + _announcement(count=1) + _message(7, 0, b"FIRST")).ljust(640, b"\0")
    retransmit = (_announcement(count=1) + _message(7, 0, b"FIRST")).ljust(640, b"\0")
    second = _message(7, 0, b"SECOND").ljust(640, b"\0")
    rows = [
        *parser.parse_frame(first),
        *parser.parse_frame(retransmit),
        *parser.parse_frame(second),
        *parser.flush(),
    ]
    messages = [row for row in rows if row["variant"] == "message"]
    assert len(messages) == 2
    assert messages[0]["text"] == "FIRST"
    assert "incomplete" not in messages[0]
    assert messages[1]["text"] == "SECOND"
    assert messages[1]["incomplete"] is True
    assert messages[1]["payload_reason"] == "missing announcement"
    assert "mes_id_hex" not in messages[1]
    assert "announcement" not in messages[1]


def test_single_ship_late_announcement_retires_after_completing_buffered_message():
    from airsweeper.listen_inmarsat import StdcParser

    parser = StdcParser()
    first = (_bulletin() + _message(7, 0, b"FIRST")).ljust(640, b"\0")
    late = _announcement(count=1).ljust(640, b"\0")
    second = _message(7, 0, b"SECOND").ljust(640, b"\0")
    rows = [
        *parser.parse_frame(first),
        *parser.parse_frame(late),
        *parser.parse_frame(second),
        *parser.flush(),
    ]
    messages = [row for row in rows if row["variant"] == "message"]
    assert len(messages) == 2
    assert messages[0]["text"] == "FIRST"
    assert messages[0]["mes_id_hex"] == "123456"
    assert "incomplete" not in messages[0]
    assert messages[1]["text"] == "SECOND"
    assert messages[1]["incomplete"] is True
    assert messages[1]["payload_reason"] == "missing announcement"
    assert "mes_id_hex" not in messages[1]
    assert "announcement" not in messages[1]


def test_single_ship_announcement_after_text_still_links_and_decodes_encoding():
    packets = (
        _bulletin()
        + _message(7, 0, bytes((0x14, 0x01)))
        + _message(7, 1, bytes((0x12, 0x12, 0x18)))
    )
    announcement = _announcement(presentation=6)
    frame = (packets + announcement).ljust(640, b"\0")
    rows = list(listen_space.signalling(frame, "inmarsat-c"))
    message = next(row for row in rows if row["variant"] == "message")
    assert message["text"] == "HELLO"
    assert message["text_encoding"] == "ita2"
    assert message["mes_id_hex"] == "123456"
    assert message["packet_numbers"] == [0, 1]


def test_single_ship_missing_part_is_marked_incomplete():
    frame = (
        _bulletin() + _announcement(count=3) + _message(7, 0, b"ONE ") + _message(7, 2, b"THREE")
    ).ljust(640, b"\0")
    rows = list(listen_space.signalling(frame, "inmarsat-c"))
    message = next(row for row in rows if row["variant"] == "message")
    assert message["packet_numbers"] == [0, 2]
    assert message["incomplete"] is True
    assert message["payload_state"] == "incomplete"
    assert message["payload_reason"] == "missing message packet"
    assert message["frame_hex"] == (_message(7, 0, b"ONE ") + _message(7, 2, b"THREE")).hex()


def test_single_ship_bad_checksum_is_skipped_and_rest_is_incomplete():
    damaged = bytearray(_message(7, 1, b"TWO"))
    damaged[4] ^= 0x01
    frame = (_bulletin() + _announcement(count=2) + _message(7, 0, b"ONE ") + bytes(damaged)).ljust(
        640, b"\0"
    )
    rows = list(listen_space.signalling(frame, "inmarsat-c"))
    messages = [row for row in rows if row["variant"] == "message"]
    assert len(messages) == 1
    assert messages[0]["packet_numbers"] == [0]
    assert messages[0]["incomplete"] is True
    assert messages[0]["payload_reason"] == "missing message packet"


def test_single_ship_binary_keeps_clear_headers_and_payload():
    payload = bytes((0x00, 0x01, 0x02, 0x03))
    frame = (_bulletin() + _announcement(count=1, presentation=7) + _message(7, 0, payload)).ljust(
        640, b"\0"
    )
    rows = list(listen_space.signalling(frame, "inmarsat-c"))
    message = next(row for row in rows if row["variant"] == "message")
    assert message["presentation"] == 7 and message["binary"] is True
    assert "text" not in message
    assert message["payload_hex"] == payload.hex()
    assert message["mes_id_hex"] == "123456" and message["logical_channel"] == 7
    assert message["frame_hex"] == _message(7, 0, payload).hex()


def test_strong_and_weak_inmarsat_c_readings_give_the_same_fields():
    frame = (
        _bulletin() + _announcement(count=2) + _message(7, 0, b"HELLO ") + _message(7, 1, b"WORLD")
    ).ljust(640, b"\0")
    samples = _iq(2, frame)
    certainty = listen_inmarsat._certainty(None, len(samples) / RATE)
    strong = list(listen_space.signalling(frame, "inmarsat-c", certainty=certainty))
    weak = [row for _, _, row in listen_inmarsat.read(samples, RATE)]
    assert len(strong) == len(weak) == 3
    for expected, actual in zip(strong, weak, strict=True):
        for key in ("timing", "time_window_s", "duration_s"):
            actual.pop(key)
        assert actual == expected
    message = next(row for row in weak if row["variant"] == "message")
    assert message["text"] == "HELLO WORLD"
    assert message["mes_id_hex"] == "123456"


def test_strong_and_weak_inmarsat_c_join_across_frames():
    first = (_bulletin() + _announcement() + _message(7, 0, b"PART ONE ")).ljust(640, b"\0")
    second = _message(7, 1, b"PART TWO").ljust(640, b"\0")
    samples = _iq_frames(2, [first, second])
    certainty = listen_inmarsat._certainty(None, len(samples) / RATE)
    strong = list(listen_space.signalling(first + second, "inmarsat-c", certainty=certainty))
    weak = [row for _, _, row in listen_inmarsat.read(samples, RATE)]
    strong_messages = [row for row in strong if row["variant"] == "message"]
    weak_messages = [row for row in weak if row["variant"] == "message"]
    assert len(strong_messages) == len(weak_messages) == 1
    for key in ("timing", "time_window_s", "duration_s"):
        weak_messages[0].pop(key)
    assert weak_messages[0] == strong_messages[0]


def test_native_inmarsat_frame_window_is_relative_to_onset():
    samples = _iq_with_frame_at(2, _bulletin())
    ((delay, check, row),) = listen_inmarsat.read(samples, RATE)
    assert check == "Fletcher-16" and row["variant"] == "bulletin"
    assert delay == pytest.approx(10.0, abs=0.01)
    assert row["timing"] == "window"
    # An STD-C frame lasts 8.64 seconds, and the event window starts at delay.
    assert row["time_window_s"] == pytest.approx(8.64, abs=0.01)
    assert row["duration_s"] == pytest.approx(row["time_window_s"], abs=0.01)
    assert delay + row["time_window_s"] <= len(samples) / RATE


def test_native_inmarsat_flush_window_is_relative_to_onset():
    fragment = _egc_packet(
        0x31, bytes((0x31, 12, 0, 0)), b"INVENTED", sequence=20, packet_number=1, continuation=True
    )
    frame = _bulletin() + fragment + _announcement(count=2) + _message(7, 0, b"PART ONE ")
    samples = _iq_with_frame_at(2, frame)
    rows = list(listen_inmarsat.read(samples, RATE))
    flushed = [row for _, _, row in rows if row["variant"] in ("SafetyNET", "message")]
    assert {row["variant"] for row in flushed} == {"SafetyNET", "message"}
    for delay, check, row in rows:
        assert check == "Fletcher-16" and row["timing"] == "window"
        assert delay == pytest.approx(10.0, abs=0.01)
        assert row["time_window_s"] == pytest.approx(8.64, abs=0.01)
        assert row["duration_s"] == pytest.approx(row["time_window_s"], abs=0.01)
        assert delay + row["time_window_s"] <= len(samples) / RATE


def test_native_joined_message_keeps_first_fragment_onset_and_window():
    first = (_bulletin() + _announcement() + _message(7, 0, b"PART ONE ")).ljust(640, b"\0")
    second = _message(7, 1, b"PART TWO").ljust(640, b"\0")
    samples = _iq_frames(2, [first, second])
    rows = list(listen_inmarsat.read(samples, RATE))
    messages = [(delay, row) for delay, _, row in rows if row["variant"] == "message"]
    assert len(messages) == 1
    delay, message = messages[0]
    assert message["text"] == "PART ONE PART TWO"
    assert delay == pytest.approx(419 / 1200 + 7 / RATE, abs=0.002)
    assert message["time_window_s"] == pytest.approx(2 * listen_inmarsat._FRAME_S, abs=0.01)
    assert message["duration_s"] == pytest.approx(message["time_window_s"], abs=0.01)
    assert delay + message["time_window_s"] <= len(samples) / RATE


def test_native_joined_message_keeps_assembled_harvest_duration():
    from types import SimpleNamespace

    from airsweeper.harvest.events import packet_events
    from airsweeper.sigmf import Meta

    first = (_bulletin() + _announcement() + _message(7, 0, b"PART ONE ")).ljust(640, b"\0")
    second = _message(7, 1, b"PART TWO").ljust(640, b"\0")
    samples = _iq_frames(2, [first, second])
    rows = list(listen_inmarsat.read(samples, RATE))
    ((delay, _, row),) = [(d, check, r) for d, check, r in rows if r["variant"] == "message"]
    assert row["duration_s"] == pytest.approx(2 * listen_inmarsat._FRAME_S, abs=0.01)
    meta = Meta("generated", "cf32_le", RATE, 1_542_000_000, 0, "2000-01-01T00:00:00Z", "gen")
    channel = SimpleNamespace(
        times=[SimpleNamespace(start=0)],
        candidate=SimpleNamespace(centre_hz=1_542_000_000, width_hz=4_000),
        seconds=len(samples) / RATE,
    )
    events = packet_events(meta, channel, f"packet-{MODE}", True, rows)
    ((kind, event),) = [
        (kind, item)
        for kind, item in events
        if kind == "messages" and item["decoded"].get("variant") == "message"
    ]
    assert kind == "messages"
    assert event["decoded"]["text"] == "PART ONE PART TWO"
    duration = event["duration_s"]
    assert duration == pytest.approx(2 * listen_inmarsat._FRAME_S, abs=0.01)
    assert event["sample_offset"] / RATE == pytest.approx(delay, abs=0.002)
    assert event["sample_offset"] / RATE == pytest.approx(0.35, abs=0.01)
    # The event span must reach the end of the second frame, where the final fragment ends.
    assert event["sample_offset"] / RATE + duration == pytest.approx(
        delay + 2 * listen_inmarsat._FRAME_S, abs=0.01
    )
