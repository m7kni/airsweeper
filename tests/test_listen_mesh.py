import numpy as np
import pytest

from airsweeper import listen_mesh
from airsweeper.channel import Channel
from airsweeper.harvest import events
from airsweeper.model import Candidate, Span
from airsweeper.sigmf import Meta
from airsweeper.synth.lora import packet
from tests.test_listen import _tool


def _harvest(iq, rate, mode, *, retain=True):
    spans = (Span(0, len(iq) / rate),)
    centre = 100_000_000
    channel = Channel(
        Candidate(-1, centre - rate // 4, centre + rate // 4, centre, 20, 20, 1, spans),
        rate,
        iq,
        spans,
        1e-6,
    )
    meta = Meta("invented", "cf32_le", rate, centre, len(iq), "2000-01-01T00:00:00Z", "invented")
    return events.packets(meta, channel, "packet-" + mode, retain)[0]


def test_clear_lora_aprs_position():
    # The comment contains a colon, even though the path is followed by the first colon.
    body = b"<\xff\x01TEST-1>APRS,TEST-2*:!0015.00S/00030.00E>invented: text"
    iq = np.pad(packet(list(body), 7, 125000, 18), 5000)
    [(kind, row)] = _harvest(iq, 250000, "lora")
    assert kind == "positions", "checked LoRa APRS fix did not reach harvest positions"
    assert row["format"] == "aprs" and row["latitude"] == -0.25 and row["longitude"] == 0.5
    assert row["check"] == "LoRa PHY CRC-16"
    decoded = row["decoded"]
    assert decoded["frame_hex"] == decoded["body_hex"] == body.hex()
    assert decoded["parties"] == [
        {"scheme": "callsign", "value": "TEST-1", "role": "sender"},
        {"scheme": "callsign", "value": "APRS", "role": "receiver"},
    ]
    [(kind, summary)] = _harvest(iq, 250000, "lora", retain=False)
    assert kind == "messages" and summary["decoded"] == {}
    assert "latitude" not in summary and "longitude" not in summary


@pytest.mark.parametrize("text", [b"!9915.00N/00030.00E>invented", b";OBJECT   _010000z"])
def test_clear_lora_aprs_does_not_store_invalid_or_dead_position(text):
    body = b"<\xff\x01TEST>APRS:" + text
    iq = np.pad(packet(list(body), 7, 125000, 18), 5000)
    [(kind, row)] = _harvest(iq, 250000, "lora")
    assert kind == "messages" and row["decoded"]["frame_hex"] == body.hex()
    assert "position_format" not in row["decoded"]


def test_clear_lora_meshcore_can_retry_with_optional_phy(tmp_path, monkeypatch):
    from airsweeper.synth import lora

    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setenv("HOME", str(tmp_path))
    body = list(range(20))
    # Leave the explicit header intact and damage a body symbol past the header.
    symbols = lora.symbols

    def damaged(data, sf, bw, cr):
        lines = symbols(data, sf, bw, cr)
        lines[8] ^= 0x3F
        return lines

    monkeypatch.setattr(lora, "symbols", damaged)
    iq = np.pad(packet(body, 8, 62500, 18, 16), 5000)
    [(kind, row)] = _harvest(iq, 125000, "meshcore")
    assert kind == "messages" and row["decoded"]["type"] == "PHY header"

    # A stand-in returns the encoder's original whitened nibbles, minus the first
    # nibble (which is in the checked header), with padding to full SF8 blocks.
    octets = [b ^ k for b, k in zip(body, lora._whitening(len(body)), strict=True)]
    octets.extend(lora._checksum(body))
    nibbles = [n for b in octets for n in (b & 15, b >> 4)][1:]
    nibbles.extend([15] * (-len(nibbles) % 8))
    _tool(
        tmp_path,
        "meshcore-phy",
        "import sys\n"
        "data = sys.stdin.buffer.read()\n"
        f"assert data[0] == 1 and len(data) == {1 + len(nibbles) // 8 * 5 * 256 * 4}\n"
        f"sys.stdout.buffer.write({bytes(nibbles)!r})\n",
    )
    [(kind, row)] = _harvest(iq, 125000, "meshcore")
    assert row["check"] == "LoRa PHY CRC-16", "packet-meshcore did not retry with meshcore-phy"
    assert row["decoded"]["decisions"] == "MeshCoreSniffer soft"
    assert "frame_hex" not in row["decoded"]  # The application is not known to be public.

    for output in (b"invalid", bytes(len(nibbles))):
        _tool(tmp_path, "meshcore-phy", f"import sys; sys.stdout.buffer.write({output!r})")
        [(_, row)] = _harvest(iq, 125000, "meshcore")
        assert row["decoded"]["type"] == "PHY header"
        assert "decisions" not in row["decoded"]


def test_clear_lora_fopts_requires_known_clear_mac_version():
    from airsweeper import lorawan

    # LinkCheckReq and DevStatusAns can share the uplink FOpts block. A non-zero
    # FPort follows, with an opaque application byte and the four-byte MIC.
    uplink = bytes.fromhex("40 01 02 03 04 04 08 00 02 06 ff 03 01 17 00 00 00 00")
    decoded = lorawan.public(uplink)
    assert decoded["options_bytes"] == 4 and "fopts" not in decoded
    assert "fopts" not in lorawan.public(uplink, mac_version="1.1")
    assert lorawan.public(uplink, mac_version="1.0.4")["fopts"] == [
        {"cid": 2, "command": "LinkCheckReq", "parameters_hex": ""},
        {"cid": 6, "command": "DevStatusAns", "parameters_hex": "ff03"},
    ]
    downlink = bytes.fromhex("60 01 02 03 04 03 08 00 02 05 01 00 00 00 00")
    assert lorawan.public(downlink, mac_version="1.0.4")["fopts"] == [
        {"cid": 2, "command": "LinkCheckAns", "parameters_hex": "0501"},
    ]
    assert "fopts" not in lorawan.public(downlink, checked=False, mac_version="1.0.4")
    for options in ("02 02 02 06", "02 80 05 01"):
        frame = bytes.fromhex("40 01 02 03 04 04 08 00 " + options + " 00 00 00 00")
        assert "fopts" not in lorawan.public(frame, mac_version="1.0.4")


def test_owned_onsets_keep_the_whole_packet():
    from airsweeper import listen_fields

    rate = 500_000
    waves = [packet(list(range(n)), 8, 250_000, 18) for n in (16, 17, 18)]
    iq = np.concatenate([np.pad(w, 2500) for w in waves])
    first, middle, last = listen_fields.packets(iq, rate, "lora")
    assert [row[2]["payload_bytes"] for row in (first, middle, last)] == [16, 17, 18]
    assert middle[2]["payload_checked"]
    # A cut may own only the first sample of a packet. Both neighbours
    # contribute to the power threshold but neither belongs to this cut.
    start = round(middle[0] * rate)
    stop = round(last[0] * rate)
    for right in (start + 1, stop):
        assert list(listen_fields.packets(iq, rate, "lora", owned=(start, right))) == [middle]


def test_long_carrier_still_needs_enough_power_in_band():
    from scipy.signal import resample_poly

    # The packet fits in the search prefix. What follows determines whether
    # the narrow channel accounts for enough power over the entire burst.
    prefix = resample_poly(packet(list(range(19)), 9, 125_000, 18), 2, 1)
    tail = np.ones(1_100_000, np.complex64)
    iq = np.concatenate([prefix, tail])
    [(delay, check, row)] = listen_mesh.read(iq, 500_000, "lora")
    assert delay == 0 and check == "LoRa PHY CRC-16" and row["payload_bytes"] == 19
    iq[len(prefix) :: 2] *= -1
    assert not list(listen_mesh.read(iq, 500_000, "lora"))


@pytest.mark.parametrize(
    ("sf", "bw", "sync", "mode"),
    [(5, 125000, 18, "lora"), (8, 62500, 18, "meshcore"), (9, 250000, 43, "meshtastic")],
)
def test_mesh(sf, bw, sync, mode):
    iq = np.pad(packet(list(range(20)), sf, bw, sync), (5000, 5000))
    rng = np.random.default_rng(2)
    noise = 0.001 * (rng.normal(size=len(iq)) + 1j * rng.normal(size=len(iq)))

    def run(x):
        return list(listen_mesh.read(x, 2 * bw, mode))

    rows = run(iq + noise)
    assert len(rows) == 1
    _, _, data = rows[0]
    assert data["payload_bytes"] == 20 and data["factor"] == sf and data["coding_rate"] == "4/5"
    assert data["payload_checked"]
    assert "body_hex" not in data
    assert not run(noise)
    assert not run(iq * np.exp(2j * np.pi * 0.45 * np.arange(len(iq))) + noise)


@pytest.mark.parametrize("factor", range(5, 13))
@pytest.mark.parametrize("coding", range(1, 5))
def test_explicit_body(factor, coding):
    body = b"<\xff\x01TEST>APRS:generated"
    x = packet(list(body), factor, 125000, 18, code_rate=coding)
    [(t, check, row)] = listen_mesh.read(np.pad(x, 6000), 250000, "lora")
    assert t >= 0 and check == "LoRa PHY CRC-16"
    assert row["body_hex"] == body.hex()
    assert row["parties"][0]["value"] == "TEST"
    # The length runs from the reported start to the end of the packet, preamble included.
    assert t + row["duration_s"] == pytest.approx((6000 + len(x)) / 250000, abs=0.0002)


@pytest.mark.parametrize("sync", [43, 52])
def test_open_headers(sync):
    if sync == 43:
        data = bytes(range(16)) + b"hidden"
    else:
        data = bytes([0x40, 1, 2, 3, 4, 2, 7, 1, 2, 3, 6]) + b"hidden" + bytes(4)
    x = np.pad(packet(list(data), 9, 250000, sync), 5000)
    [(_, check, row)] = listen_mesh.read(x, 500000, "lora")
    assert check == "LoRa PHY CRC-16" and "hidden" not in repr(row)
    assert "body_hex" not in row
    if sync == 43:
        assert row["source"] == 0x07060504 and row["destination"] == 0x03020100
        assert row["packet_id"] == 0x0B0A0908 and "port" not in row
    else:
        assert row["device_address"] == 0x04030201 and row["counter_low16"] == 263
        assert row["port"] == 6 and not row["mic_checked"]


def test_bad_payload_check(monkeypatch):
    from airsweeper.synth import lora

    checksum = lora._checksum
    monkeypatch.setattr(lora, "_checksum", lambda data: [v ^ 1 for v in checksum(data)])
    x = np.pad(packet(list(range(20)), 9, 250000, 43), 5000)
    for a in [x, x[:-10000]]:
        [(_, check, row)] = listen_mesh.read(a, 500000, "lora")
        assert not row["payload_checked"] and "header" in check
        assert "source" not in row and "body_hex" not in row


@pytest.mark.parametrize("subtype", [None, 0, 1, 2])
def test_lorawan_join(subtype):
    from airsweeper import listen_devices

    join = subtype is None
    prefix = b"\x00" if join else bytes([0xC0, subtype])
    network = bytes(range(8)) if subtype in (None, 1) else bytes(range(3))
    body = prefix + network + bytes(range(8, 16)) + b"\x12\x34" + bytes(4)
    x = np.pad(packet(list(body), 7, 125000, 52), 5000)
    [(_, check, data, _, _)] = listen_devices.packets(x, 250000, "lorawan")
    assert check == "LoRa PHY CRC-16" and not data["mic_checked"]
    assert data["device_eui"] == "0f0e0d0c0b0a0908"
    assert data["parties"][0]["role"] == "sender"
    assert data["join_eui" if len(network) == 8 else "network_id"] == network[::-1].hex()
    assert data["device_nonce" if join else "rejoin_counter"] == 0x3412
    assert "body_hex" not in data
    for bad in (body[:-1], body + b"X", b"\xc0\x03" + body[2:]):
        wave = np.pad(packet(list(bad), 7, 125000, 52), 5000)
        assert not list(listen_devices.packets(wave, 250000, "lorawan"))


def test_lorawan_bad_check(monkeypatch):
    from airsweeper.synth import lora

    monkeypatch.setattr(lora, "_checksum", lambda data: [1, 2])
    x = np.pad(packet([0] * 23, 7, 125000, 52), 5000)
    assert not list(listen_mesh.read(x, 250000, "lorawan"))


def test_lorawan_downlink_without_crc(monkeypatch):
    from airsweeper.synth import lora

    # RP002: inverted spectrum, explicit header with the payload CRC bit clear.
    def header(length, code):
        bits = f"{length:08b}{code:03b}0"
        check = 0
        for mask in lora.HEADER_CHECK:
            check = 2 * check + (int(bits, 2) & int(mask, 2)).bit_count() % 2
        return [length >> 4, length & 15, code << 1, check >> 4, check & 15]

    monkeypatch.setattr(lora, "_header", header)
    monkeypatch.setattr(lora, "_checksum", lambda data: [])
    for kind in (0x60, 0xA0, 0x40):
        data = [kind, 0, 0, 0, 0, 0x10, 7, 0] + [0] * 4
        wave = np.pad(packet(data, 12, 125000, 52), 5000)
        assert not list(listen_mesh.read(wave, 250000, "lorawan"))
        rows = list(listen_mesh.read(wave.conj(), 250000, "lorawan"))
        if kind == 0x40:
            assert not rows
            continue
        assert rows, "missing unchecked downlink"
        [(_, check, row)] = rows
        assert row["direction"] == "downlink" and row["frame_pending"]
        assert row["counter_low16"] == 7 and row["confirmed"] == (kind == 0xA0)
        assert not row["payload_checked"] and not row["payload_crc_present"]
        assert not row["mic_checked"] and "header" in check
        assert {"body_hex", "device_address", "header_hex", "parties"}.isdisjoint(row)
        assert not list(listen_mesh.read(wave.conj()[:-20000], 250000, "lorawan"))


@pytest.mark.parametrize("factor", [10, 11, 12])
def test_ldro_retry(monkeypatch, factor):
    from airsweeper.synth import lora

    # Select the opposite LDRO setting in the encoder without changing the chirps.
    symbols = lora.symbols
    other_bw = 62500 if factor == 10 else 500000
    monkeypatch.setattr(lora, "symbols", lambda data, sf, bw, cr: symbols(data, sf, other_bw, cr))
    wave = packet(list(range(32)), factor, 125000, 18)
    [(delay, check, row)] = listen_mesh.read(np.pad(wave, 5000), 250000, "lora")
    assert row["payload_checked"], "missing LDRO retry"
    assert check == "LoRa PHY CRC-16" and row["payload_bytes"] == 32
    assert delay + row["duration_s"] == pytest.approx((5000 + len(wave)) / 250000, abs=0.0002)


@pytest.mark.parametrize("factor", [10, 11, 12])
def test_sub_noise_chirps(factor):
    rate = 250000
    wave = packet(list(range(19)), factor, 125000, 18)
    start = 178321
    signal = np.pad(wave, (start, 10000))
    for seed in range(3):
        rng = np.random.default_rng(seed)
        noise = (rng.normal(size=len(signal)) + 1j * rng.normal(size=len(signal))).astype("c8")
        assert not list(listen_mesh.read(noise, rate, "lora"))
        # Unit chirp power against two units of noise power (-3 dB).
        rows = list(listen_mesh.read(signal + noise, rate, "lora"))
        assert rows, "missing sub-noise frame"
        [(delay, check, row)] = rows
        assert delay == pytest.approx(start / rate, abs=0.0002)
        assert check == "LoRa PHY CRC-16" and row["factor"] == factor
        assert row["bandwidth_hz"] == 125000 and row["payload_bytes"] == 19
        assert not list(listen_mesh.read(signal + noise, rate, "lora", owned=(0, start - 100)))
        onset = round(delay * rate)
        assert not list(listen_mesh.read(signal + noise, rate, "lora", owned=(0, onset)))
        assert (
            list(listen_mesh.read(signal + noise, rate, "lora", owned=(onset, onset + 1))) == rows
        )


@pytest.mark.parametrize("preamble", [8, 12, 16])
def test_sub_noise_preamble_extent(preamble):
    rate = 500000
    wave = packet(list(range(19)), 11, 250000, 43, preamble=preamble)
    start = 237123
    signal = np.pad(wave, (start, 10000))
    rng = np.random.default_rng(21)
    iq = signal + (rng.normal(size=len(signal)) + 1j * rng.normal(size=len(signal))).astype("c8")
    rows = list(listen_mesh.read(iq, rate, "meshtastic"))
    [(delay, check, row)] = rows
    assert check == "LoRa PHY CRC-16"
    assert delay == pytest.approx(start / rate, abs=0.0002), "wrong weak preamble onset"
    assert row["duration_s"] == pytest.approx(len(wave) / rate, abs=0.0002)
    # The cut falls within the preamble. Only the first cut owns the packet.
    cut = start + 4096
    assert list(listen_mesh.read(iq, rate, "meshtastic", owned=(0, cut))) == rows
    assert not list(listen_mesh.read(iq, rate, "meshtastic", owned=(cut, len(iq))))


@pytest.mark.parametrize("leading_packet", [False, True])
def test_sub_noise_inside_power_edge(leading_packet):
    # The noise jumps once and stays high across both packet positions. The
    # second preamble lies beyond the burst reader's initial search window.
    rate = 250000
    edge = 120000
    start = edge + 350000
    weak = packet(list(range(19)), 10, 125000, 18)
    rng = np.random.default_rng(37)
    size = start + len(weak) + 10000
    iq = (rng.normal(size=size) + 1j * rng.normal(size=size)).astype("c8")
    iq[:edge] *= 0.01
    if leading_packet:
        strong = packet(list(range(23)), 10, 125000, 18)
        iq[edge : edge + len(strong)] += 8 * strong
    iq[start : start + len(weak)] += weak
    rows = list(listen_mesh.read(iq, rate, "lora"))
    assert [row[2]["payload_bytes"] for row in rows] == ([23, 19] if leading_packet else [19]), (
        "missing late frame inside power edge"
    )
    assert all(row[2]["payload_checked"] for row in rows)
    assert rows[-1][0] == pytest.approx(start / rate, abs=0.0002)
    # Cut between the strong burst's power edge and its first full chirp.
    cut = edge - 5
    left = list(listen_mesh.read(iq, rate, "lora", owned=(0, cut)))
    right = list(listen_mesh.read(iq, rate, "lora", owned=(cut, size)))
    assert left == rows[:-1] and right == rows[-1:]


def test_sub_noise_scan_budget(monkeypatch):
    from scipy import fft

    # Bound FFT work, not wall time. A full preamble search per symbol exceeds
    # this budget even at one bandwidth and one spreading factor.
    transform = fft.fft
    samples = 0

    def counted(x, *args, **kwargs):
        nonlocal samples
        samples += x.size
        return transform(x, *args, **kwargs)

    monkeypatch.setattr(fft, "fft", counted)
    rng = np.random.default_rng(9)
    noise = (rng.normal(size=1000000) + 1j * rng.normal(size=1000000)).astype("c8")
    assert not list(listen_mesh.read(noise, 500000, "lora"))
    assert samples < 12 * noise.size


def test_sub_noise_after_strong_packet():
    from scipy.signal import resample_poly

    strong = packet(list(range(20)), 11, 250000, 43, preamble=16)
    weak = resample_poly(packet(list(range(19)), 12, 125000, 18), 2, 1)
    wave = np.concatenate([np.pad(strong * 10, 10000), weak, np.zeros(5000)])
    rng = np.random.default_rng(7)
    noise = (rng.normal(size=len(wave)) + 1j * rng.normal(size=len(wave))) / np.sqrt(2)
    rows = list(listen_mesh.read(wave + noise, 500000, "lora"))
    assert [(row["factor"], row["payload_checked"]) for _, _, row in rows] == [
        (11, True),
        (12, True),
    ]


def test_lorawan_data_boundaries():
    from airsweeper import lorawan

    head = bytes.fromhex("60 01 02 03 04 b0 08 00")
    fields = lorawan.public(head + bytes(4))
    assert fields["frame_pending"] and fields["ack"] and fields["adr"]
    assert "port" not in fields and fields["parties"][0]["role"] == "receiver"
    assert not lorawan.public(head + bytes(5))
    options = bytes.fromhex("40 01 02 03 04 02 08 00")
    assert not lorawan.public(options + bytes(5))
    assert not lorawan.public(options + bytes(8))
    assert not lorawan.public(b"\x20" + bytes(16))


@pytest.mark.parametrize("sync, profile", [(0x2B, "meshtastic"), (0x12, "lora"), (0x34, "lorawan")])
def test_signed_sync_on_mesh_preset(sync, profile):
    iq = packet(list(range(20)), 11, 250000, sync)
    if sync == 0x2B:
        # Shift the second sync chirp from +88 to -40 bins.
        iq[9 * 4096 : 10 * 4096] = np.roll(iq[:4096], 80)
    ((_, _, row),) = listen_mesh.read(np.pad(iq, 5000), 500000, "lora")
    assert row["sync"] == sync and row["profile_hint"] == profile
    assert row["payload_checked"]


@pytest.mark.parametrize("ppm", [-8, 8])
def test_long_packet_clock_error(ppm):
    iq = packet(list(range(48)), 11, 250000, 0x2B, 16)
    n = np.arange(len(iq))
    sampled = np.interp(n * (1 + ppm * 1e-6), n, iq)
    shifted = sampled * np.exp(2j * np.pi * ppm * 870 * n / 500000)
    ((_, _, row),) = listen_mesh.read(np.pad(shifted.astype("c8"), 5000), 500000, "lora")
    assert row["payload_checked"] and row["payload_bytes"] == 48
