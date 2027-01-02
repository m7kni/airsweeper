"""Broadcast timing and network fields from generated downlink bursts."""

import json
import sqlite3
from contextlib import closing

import numpy as np
from scipy.signal import resample_poly

from airsweeper import cli, listen
from airsweeper.listen.tetra import blocks
from airsweeper.synth.base import fm
from airsweeper.synth.scene import write_scene
from airsweeper.synth.tetra import make_down, make_up


def test_broadcast(tmp_path):
    iq = resample_poly(make_down(np.random.default_rng(1), 6), 2, 3)
    write_scene(tmp_path / "recordings", "demo", iq, 440000000, 48000)
    path = tmp_path / "out" / "listen.db"
    args = [
        "listen",
        "440",
        "--mode",
        "tetra-bsch",
        "--data",
        str(tmp_path),
        "--out",
        str(path.parent),
        "--database",
        str(path),
    ]
    assert cli.main(args) == 1
    assert not path.exists()
    for _ in range(2):
        assert cli.main([*args, "--save-data"]) == 0
        with closing(sqlite3.connect(path)) as db:
            rows = db.execute(
                "select fields,raw from messages where protocol='tetra' and passed=1 order by utc"
            ).fetchall()
            assert 5 <= len(rows) <= 6
            offsets = []
            for fields, raw in rows:
                row = json.loads(fields)
                f = row["decoded"]
                assert f["parties"] == [
                    {"scheme": "tetra-network", "role": "network", "value": "999:13579"}
                ]
                assert f["frame"] == 18 and f["late_entry"] == 1
                assert len(raw) == 10 and raw[-1] & 15 == 0 and f["frame_bits"] == 76
                offsets.append(row["sample_offset"])
            assert min(np.diff(offsets)) > 45000


def test_tetra_bsch_extraction_preserves_passband(tmp_path, monkeypatch):
    rate = 144_000
    offset = 24_000
    probe_seconds, frame_seconds = 0.1, 2
    # Measure the bank on either side of the 18 kBd frame's 12.15 kHz RRC edge.
    tones = (-15_000, -12_000, 0, 12_000, 15_000)
    probe = 0.1 * sum(fm(np.full(round(rate * probe_seconds), offset + hz), rate) for hz in tones)
    shaped = make_down(np.random.default_rng(1), frame_seconds)
    frame = resample_poly(shaped, 2, 1)
    frame *= 0.3 * fm(np.full(frame.size, offset), rate)
    write_scene(tmp_path / "recordings", "demo", np.r_[probe, frame], 440_000_000, rate)

    # Observe the real extracted IQ before the reader's own matched filter.
    # The CLI still extracts, decodes and saves through the usual path.
    extract = listen.extract
    extracted = []

    def observe(*args, **kwargs):
        paths = extract(*args, **kwargs)
        extracted.append(np.fromfile(paths[0], dtype=np.complex64))
        return paths

    monkeypatch.setattr(listen, "extract", observe)
    database = tmp_path / "out" / "listen.db"
    assert (
        cli.main(
            [
                "listen",
                "440.024",
                "--mode",
                "tetra-bsch",
                "--data",
                str(tmp_path),
                "--out",
                str(database.parent),
                "--database",
                str(database),
                "--save-data",
            ]
        )
        == 0
    )
    (iq,) = extracted
    # Use the middle 20 ms of the probe, clear of both transitions.
    samples_per_50th = round(iq.size / (probe_seconds + frame_seconds) / 50)
    window = iq[2 * samples_per_50th : 3 * samples_per_50th]
    spectrum = np.abs(np.fft.fft(window)) / window.size
    assert np.allclose(spectrum[np.array(tones) // 50], 0.1, atol=0.002), (
        "TETRA extraction does not preserve a 30 kHz flat passband"
    )

    # Compare both RRC skirts beyond the old 10.5 kHz cut-off, not just probe tones.
    # The same central second at each rate gives matching 1 Hz bins.
    reference = 0.3 * shaped[36_000:108_000]
    received = iq[30 * samples_per_50th : 80 * samples_per_50th]
    for side in (-1, 1):
        bins = side * np.arange(10_500, 12_150)
        before = np.linalg.norm(np.fft.fft(reference)[bins]) / reference.size
        after = np.linalg.norm(np.fft.fft(received)[bins]) / received.size
        assert before > 0 and np.isclose(after, before, rtol=0.02)

    with closing(sqlite3.connect(database)) as db:
        rows = db.execute("select fields from messages where protocol='tetra' and passed=1")
        decoded = [json.loads(fields)["decoded"] for (fields,) in rows]
    assert [
        (f["mcc"], f["mnc"], f["frame"], f["frame_bits"]) for f in decoded if f["type"] == "sync"
    ] == [
        (999, 13579, 18, 76),
        (999, 13579, 18, 76),
    ]


def test_no_broadcast():
    rng = np.random.default_rng(9)
    iq = resample_poly(make_down(rng, 3), 2, 3)
    assert not list(blocks(rng.permutation(iq)))
    assert not list(blocks((iq * np.exp(0.5j * np.pi * np.arange(len(iq)))).astype("c8")))
    assert not list(blocks(resample_poly(make_up(rng, 3), 2, 3)))


def test_clear_system_information():
    iq = resample_poly(make_down(np.random.default_rng(1), 3, sysinfo=True), 2, 3)
    rows = list(blocks(iq))
    sync = {at for at, f in rows if f["type"] == "sync"}
    # Match the stored BSCH timestamp plus the 94-symbol gap, including rounding.
    assert all(at - 251 in sync for at, f in rows if f["type"] == "sysinfo")
    info = [f for _, f in rows if f["type"] == "sysinfo"]
    assert len(info) >= 2
    assert info[0]["measurements"] == [{"name": "main_carrier", "unit": "Hz", "value": 403081250}]
    assert info[0]["voice"] and info[0]["location_area"] == 1234


def _downlink(text, size):
    data = np.array([int(b) for b in text.ljust(size, "0")], np.uint8)
    iq = resample_poly(make_down(np.random.default_rng(8), 2, broadcast=data), 2, 3)
    return [d for _, d in blocks(iq) if d["type"] != "sync"]


def test_access_define():
    bits = "100111010100010111101100011011010101010101010100"
    found = _downlink(bits, 124)
    assert len(found) > 10
    assert found[0]["access_code"] == 2 and found[0]["immediate"] == 10
    assert found[0]["subscriber_class"] == 43690
    assert found[0]["frame_bits"] == 48
    assert not _downlink(bits[:-3] + "000", 124)


def test_network_broadcast():
    # All-stations MAC-RESOURCE, BL-UDATA, MLE, D-NWRK-BROADCAST.
    body = "0000010101010000100100011010011101001"
    neighbour = "00111101010000011110111000100010011010010000000"
    size = (40 + len(body + neighbour) + 7) // 8
    header = "0010000" + f"{size:06b}" + "001"
    bits = header + "1" * 24 + body + neighbour
    found = _downlink(bits, 268)
    assert len(found) > 10
    assert found[0]["neighbours"][0]["carrier"] == 123
    assert found[0]["neighbours"][0]["location_area"] == 1234
    assert found[0]["frame_bits"] == size * 8
    encrypted = _downlink(bits[:4] + "01" + bits[6:], 268)
    assert encrypted and all(row["type"] == "mac-resource" for row in encrypted)
    assert all(row["encryption_mode"] == 1 and row["payload_skipped"] is True for row in encrypted)
    assert all("neighbours" not in row and "frame_hex" not in row for row in encrypted)
    assert not _downlink(bits[:16] + "0" + bits[17:], 268)


def test_access_assignment():
    from airsweeper.listen.tetra import _assign
    from airsweeper.synth.tetra import _scrambling, _turns

    # Matrix row one selects assigned access with a zero usage marker.
    word = np.array([int(b) for b in "100000000000001001101101100000"], np.uint8)
    cell = {"colour_code": 0, "parties": [], "frame": 18, "slot": 4}
    values = np.exp(0.25j * np.pi * _turns(word ^ _scrambling(30)))
    result = _assign(values, cell, 1)
    assert result is not None and result["frame"] == 1 and result["slot"] == 1
    assert result["header"] == 2 and result["downlink_marker"] == 0
    control = _assign(values, cell, 0)
    assert control is not None and "access_code_1" in control
    values[-1] *= -1
    assert _assign(values, cell, 0) is None


def test_other_network_broadcasts():
    def read(mle):
        body = "0000010101" + mle
        size = (40 + len(body) + 7) // 8
        return _downlink("0010000" + f"{size:06b}" + "001" + "1" * 24 + body, 268)

    channel = "0101" + "010001010010100000" + "01101"
    ext = read("0111" + "10001" + channel + "00000")
    assert ext[0]["type"] == "network-extension"
    assert ext[0]["classes"][0]["relative_power"] == 13
    assert ext[0]["classes"][0]["identifier"] == 5
    removal = read("11100011" + "100001" + "010111" + "000000")
    assert removal[0]["remove_ca"] == [{"identifier": 11, "remove_cell": True}]
    neighbour = "00001111" + "0" * 12 + "1" + "110" + "000011111111" + "0010100"
    da = read("11100000001" + "0000001001" + neighbour + "000000")
    assert da[0]["neighbours_da"][0]["carrier"] == 255
    assert da[0]["neighbours_da"][0]["load"] == 6
    assert not read("011110011" + channel)
    assert not read("1111111")


def test_broadcast_sds():
    def read(body, *, private=False, cipher=False):
        size = (40 + len(body) + 10 + 7) // 8
        header = ("0010010" if cipher else "0010000") + f"{size:06b}" + "001"
        address = "1" * 23 + str(int(not private))
        return _downlink(header + address + "0000010010" + body, 268)

    sender = "01" + f"{123:024b}"
    sds = "01111" + sender
    assert read("01000" + sender + "0" * 15 + "10")[0]["status"] == 1
    assert read(sds + "10" + "1" * 64 + "0")[0]["data_hex"] == "ff" * 8
    text = sds + "11" + f"{32:011b}" + "000000100000000101001111010010110"
    assert read(text)[0]["text"] == "OK"
    # Clear addressed CMCE is in scope too. An SSI alone does not say group or individual.
    addressed = read(text, private=True)[0]
    assert addressed["type"] == "sds" and addressed["text"] == "OK"
    assert addressed["destination"] == (1 << 24) - 2
    assert "broadcast_address" not in addressed
    addressed_cipher = read(text, private=True, cipher=True)[0]
    assert addressed_cipher["type"] == "mac-resource"
    assert addressed_cipher["destination"] == (1 << 24) - 2
    assert addressed_cipher["encrypted"] is True and addressed_cipher["payload_skipped"] is True
    assert "text" not in addressed_cipher and "frame_hex" not in addressed_cipher
    unknown = sds + "11" + f"{16:011b}" + "11111111000000000"
    assert not read(unknown, private=True)
    cipher_header = read(text, cipher=True)[0]
    assert cipher_header["type"] == "mac-resource"
    assert cipher_header["broadcast_address"] == (1 << 24) - 1
    assert cipher_header["encrypted"] is True and cipher_header["payload_skipped"] is True
    assert "text" not in cipher_header and "frame_hex" not in cipher_header
    protected = read(sds + "11" + f"{16:011b}" + "10001000111111110")[0]
    assert protected["encrypted"] and "frame_hex" not in protected and "data_hex" not in protected
    assert not read(sds + "11" + "1" * 11)


def test_clear_fragmented_sds():
    # EN 300 392-2 tables 21.55, 21.57 and 21.59. Split mid-octet and
    # include both a fill marker and unrelated trailing data in the final block.
    text = b"ABC" * 21
    payload = np.unpackbits(np.frombuffer(b"\x02\x01" + text, dtype=np.uint8))
    resource = f"0000000111111001{42:024b}0000010010"
    sds = f"0111101{123:024b}11{len(payload):011b}" + "".join(map(str, payload)) + "0"
    start = (resource + sds)[:268]
    rest = (resource + sds)[268:]
    middle = "0100" + rest[:264]
    last = rest[264:]
    size = (13 + len(last) + 1 + 7) // 8
    end = (f"01110{size:06b}00" + last + "1").ljust(size * 8, "0").ljust(268, "1")

    def receive(*parts):
        series = tuple(np.array(list(map(int, part)), np.uint8) for part in parts)
        iq = make_down(np.random.default_rng(8), 2, sequence=series)
        return [d for _, d in blocks(resample_poly(iq, 2, 3)) if d["type"] == "sds"]

    found = receive(start, middle, end)
    assert found, "lost a clear fragmented short message"
    assert {(d["destination"], d["text"], d["fragments"]) for d in found} == {
        (42, text.decode(), 3)
    }
    assert not receive(start, end)
    assert not receive(start, middle, "0" * 268, end)
    assert not receive(start, middle, start, end)
    assert not receive(start, middle, end[:5] + "111111" + end[11:])


def test_fragmented_sds_window_boundary():
    # Eight consecutive full slots span 397 ms. Find the end in an uncut
    # recording, then put the very same bursts across the four-second boundary.
    text = b"ABCDEFGHIJKLMNO" * 15
    payload = np.unpackbits(np.frombuffer(b"\x02\x01" + text, dtype=np.uint8))
    resource = f"0000000111111001{42:024b}0000010010"
    sds = f"0111101{123:024b}11{len(payload):011b}" + "".join(map(str, payload)) + "0"
    parts = [(resource + sds)[:268]]
    rest = (resource + sds)[268:]
    while len(rest) > 251:
        parts.append("0100" + rest[:264])
        rest = rest[264:]
    size = (13 + len(rest) + 1 + 7) // 8
    parts.append((f"01110{size:06b}00" + rest + "1").ljust(268, "0"))
    series = tuple(np.array(list(map(int, part)), np.uint8) for part in parts)
    iq = resample_poly(make_down(np.random.default_rng(8), 3, sequence=series), 2, 3)
    rate = 48_000

    def messages(samples):
        return [(at, d["text"], d["fragments"]) for at, d in blocks(samples) if d["type"] == "sds"]

    original = messages(iq)
    at = next(
        at
        for at, value, count in original
        if rate < at < 2 * rate and value == text.decode() and count == 8
    )
    target = 4 * rate + 7200
    shifted = np.pad(iq, (target - at, 0))
    hits = [row for row in messages(shifted) if abs(row[0] - target) < rate // 4]
    assert hits, "lost a clear short message spanning the reader boundary"
    assert hits == [(target, text.decode(), 8)]

    # Erase one whole burst just before the boundary. No later continuation
    # may revive the original start, even when the surviving bursts are valid.
    gap = target - 3 * 2720
    shifted[gap - 32 : gap + 650] = 0
    assert not any(abs(pos - target) < rate // 4 for pos, _, _ in messages(shifted))


def test_failed_bsch_partial_window_boundary():
    # A failed BSCH block inside the 100 ms context around a four-second window
    # boundary is visible to both windows; only the owning window may emit it.
    iq = resample_poly(make_down(np.random.default_rng(8), 2), 2, 3)
    at = next(at for at, f in blocks(iq) if f["type"] == "sync")
    # Break the middle of the 60-symbol BSCH block before the sync training so
    # the training still matches while the block fails its checksum.
    iq[at + 40 : at + 120] = 0
    rate = 48_000
    for target in (4 * rate - 2400, 4 * rate + 2400):
        shifted = np.pad(iq, (target - at, 0))
        partials = [(pos, d) for pos, d in blocks(shifted, partials=True) if "partial_decode" in d]
        assert [pos for pos, _ in partials] == [target], "duplicate partial across windows"
        fields = partials[0][1]
        assert fields["passed"] is False
        assert fields["partial_decode"] == {
            "reason": "check_failed",
            "corrected": 0,
            "fields": [
                "type",
                "variant",
                "frame",
                "multiframe",
                "mcc",
                "mnc",
                "frame_hex",
                "bytes",
                "bytes_hex",
                "frame_bits",
            ],
        }
        decoded = fields["decoded"]
        assert decoded["frame_bits"] == 120
        assert len(decoded["bytes"]) == 10
        assert decoded["frame_hex"] == decoded["bytes_hex"] and len(decoded["frame_hex"]) == 20


def test_aach_three_uncertain_bits():
    from airsweeper.listen.tetra import _assign
    from airsweeper.synth.tetra import _scrambling, _turns

    word = np.array([int(b) for b in "100000000000001001101101100000"], np.uint8)
    cell = {"colour_code": 0, "parties": [], "frame": 18, "slot": 4}
    values = np.exp(0.25j * np.pi * _turns(word ^ _scrambling(30)))
    for i in (0, 4, 13):
        values.imag[i] *= -0.1
    result = _assign(values, cell, 1)
    assert result is not None, "lost a correctable access assignment"
    assert result["header"] == 2 and result["downlink_marker"] == 0
    assert result["corrected_bits"] == 3
    values.real[6] *= -0.1
    assert _assign(values, cell, 1) is None


def test_listen_saves_clear_allocated_grant(tmp_path):
    # SSI with usage marker, a standard channel allocation and a BL-UDATA grant.
    allocation = "0000101100" + f"{73:012b}" + "001"
    grant = "01011" + f"{17:014b}" + "010000"
    body = f"110{42:024b}{5:06b}001" + allocation + "0010010" + grant
    size = (13 + len(body) + 7) // 8
    bits = "0010000" + f"{size:06b}" + body
    data = np.array([int(b) for b in bits.ljust(268, "0")], np.uint8)
    iq = resample_poly(make_down(np.random.default_rng(8), 2, broadcast=data), 2, 3)
    write_scene(tmp_path / "recordings", "demo", iq, 440_000_000, 48_000)
    database = tmp_path / "out" / "listen.db"
    args = ["listen", "440", "--mode", "tetra-bsch", "--data", str(tmp_path), "--save-data"]
    assert cli.main([*args, "--out", str(database.parent), "--database", str(database)]) == 0
    with closing(sqlite3.connect(database)) as db:
        rows = db.execute("select fields from messages where protocol='tetra' and passed=1")
        decoded = [json.loads(fields)["decoded"] for (fields,) in rows]
    assert {
        (f["carrier"], f["usage_marker"], f["call_id"])
        for f in decoded
        if f["type"] == "d-tx-granted"
    } == {(73, 5, 17)}


def test_addressed_calls_and_location():
    def receive(cmce):
        body = "0000010010" + cmce
        size = (40 + len(body) + 7) // 8
        return _downlink("0010000" + f"{size:06b}001{42:024b}" + body, 268)

    call = f"{17:014b}"
    setup = "00111" + call + "000100" + "00000100" + "01000100"
    grant = "01011" + call + "010000"
    for body, kind in ((setup, "d-setup"), (grant, "d-tx-granted")):
        fields = receive(body)[0]
        assert fields["type"] == kind and fields["destination"] == 42
        assert fields["call_id"] == 17 and fields["transmission_grant"] == 1
    encrypted_grant = receive(grant[:-3] + "100")[0]
    assert encrypted_grant["type"] == "d-tx-granted"
    assert encrypted_grant["call_id"] == 17 and encrypted_grant["encryption_control"] is True
    encrypted_setup = receive(setup[:28] + "1" + setup[29:])[0]
    assert encrypted_setup["type"] == "d-setup" and encrypted_setup["basic_service"] == 20
    assert encrypted_setup["call_id"] == 17
    assert not receive(grant[:-2] + "1" + grant[-1])
    assert not receive(setup[:27])

    # TS 100 392-18-1 table 6.1: one quantisation step either side of zero.
    lip = "00001010" + "0000" + "1" * 25 + f"{1:024b}" + "0" * 23
    sds = "0111101" + f"{123:024b}11{len(lip):011b}"
    report = receive(sds + lip + "0")[0]
    assert report["longitude"] == -360 / 2**25 and report["latitude"] == 180 / 2**24
    assert not receive(sds[:-11] + f"{len(lip) - 1:011b}" + lip[:-1] + "0")
