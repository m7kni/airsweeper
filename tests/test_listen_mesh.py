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


# Independent test-only crypto and framing builders from NIST FIPS 197, RFC 8032,
# Meshtastic firmware/protobufs, and MeshCore docs/payloads.md.
def _gf_mul(a: int, b: int) -> int:
    out = 0
    for _ in range(8):
        if b & 1:
            out ^= a
        hi = a & 0x80
        a = (a << 1) & 0xFF
        if hi:
            a ^= 0x1B
        b >>= 1
    return out


def _aes_sbox() -> tuple[int, ...]:
    table = [0] * 256
    table[0] = 0x63
    for x in range(1, 256):
        inv = 1
        base = x
        exp = 254
        while exp:
            if exp & 1:
                inv = _gf_mul(inv, base)
            base = _gf_mul(base, base)
            exp >>= 1
        s = inv
        for shift in (1, 2, 3, 4):
            s ^= ((inv << shift) | (inv >> (8 - shift))) & 0xFF
        table[x] = s ^ 0x63
    return tuple(table)


_TEST_SBOX = _aes_sbox()


def _test_aes128_encrypt_block(key: bytes, block: bytes) -> bytes:
    words = [list(key[i : i + 4]) for i in range(0, 16, 4)]
    rcon = 1
    for i in range(4, 44):
        temp = words[i - 1][:]
        if i % 4 == 0:
            temp = [_TEST_SBOX[b] for b in temp[1:] + temp[:1]]
            temp[0] ^= rcon
            rcon = _gf_mul(rcon, 2)
        words.append([a ^ b for a, b in zip(words[i - 4], temp, strict=True)])
    state = [b ^ k for b, k in zip(block, key, strict=True)]
    for rnd in range(1, 11):
        state = [_TEST_SBOX[b] for b in state]
        # ShiftRows on column-major 4x4 state
        state = [state[(r + 4 * ((c + r) % 4))] for c in range(4) for r in range(4)]
        if rnd < 10:
            mixed = []
            for c in range(4):
                s0, s1, s2, s3 = state[4 * c : 4 * c + 4]
                mixed.extend(
                    [
                        _gf_mul(s0, 2) ^ _gf_mul(s1, 3) ^ s2 ^ s3,
                        s0 ^ _gf_mul(s1, 2) ^ _gf_mul(s2, 3) ^ s3,
                        s0 ^ s1 ^ _gf_mul(s2, 2) ^ _gf_mul(s3, 3),
                        _gf_mul(s0, 3) ^ s1 ^ s2 ^ _gf_mul(s3, 2),
                    ]
                )
            state = mixed
        rk = [b for w in words[4 * rnd : 4 * rnd + 4] for b in w]
        state = [a ^ b for a, b in zip(state, rk, strict=True)]
    return bytes(state)


def _test_aes128_ctr(key: bytes, nonce12: bytes, data: bytes) -> bytes:
    out = bytearray()
    for block_idx, pos in enumerate(range(0, len(data), 16)):
        stream = _test_aes128_encrypt_block(key, nonce12 + block_idx.to_bytes(4, "big"))
        chunk = data[pos : pos + 16]
        out.extend(a ^ b for a, b in zip(chunk, stream, strict=False))
    return bytes(out)


def _test_aes128_ecb_encrypt(key: bytes, data: bytes) -> bytes:
    pad = (-len(data)) % 16
    padded = data + bytes(pad)
    return b"".join(
        _test_aes128_encrypt_block(key, padded[i : i + 16]) for i in range(0, len(padded), 16)
    )


def _pb_varint(value: int) -> bytes:
    if value < 0:
        value &= (1 << 64) - 1
    out = bytearray()
    while True:
        chunk = value & 0x7F
        value >>= 7
        if value:
            out.append(chunk | 0x80)
        else:
            out.append(chunk)
            return bytes(out)


def _pb_field(num: int, wire: int, payload: bytes) -> bytes:
    tag = _pb_varint((num << 3) | wire)
    if wire == 2:
        return tag + _pb_varint(len(payload)) + payload
    return tag + payload


def _pb_float(num: int, value: float) -> bytes:
    import struct

    return _pb_field(num, 5, struct.pack("<f", value))


def _pb_sfixed32(num: int, value: int) -> bytes:
    return _pb_field(num, 5, value.to_bytes(4, "little", signed=True))


def _pb_fixed32(num: int, value: int) -> bytes:
    return _pb_field(num, 5, value.to_bytes(4, "little"))


def _meshtastic_frame(
    portnum: int,
    payload: bytes,
    *,
    source: int = 0x11223344,
    dest: int = 0xFFFFFFFF,
    packet_id: int = 0x55667788,
    channel_hash: int = 0x08,
    key: bytes = bytes.fromhex("d4f1bb3a20290759f0bcffabcf4e6901"),
    raw_data_pb: bytes | None = None,
) -> bytes:
    data_pb = (
        raw_data_pb
        if raw_data_pb is not None
        else _pb_field(1, 0, _pb_varint(portnum)) + _pb_field(2, 2, payload)
    )
    nonce12 = packet_id.to_bytes(4, "little") + bytes(4) + source.to_bytes(4, "little")
    enc = _test_aes128_ctr(key, nonce12, data_pb)
    header = (
        dest.to_bytes(4, "little")
        + source.to_bytes(4, "little")
        + packet_id.to_bytes(4, "little")
        + bytes([0x63, channel_hash, 0, 0])
    )
    return header + enc


def _ed25519_sign(seed: bytes, message: bytes) -> tuple[bytes, bytes]:
    """Minimal RFC 8032 Ed25519 signer for synthetic MeshCore ADVERT test vectors."""
    import hashlib

    p = (1 << 255) - 19
    L = (1 << 252) + 27742317777372353535851937790883648493
    d = (-121665 * pow(121666, p - 2, p)) % p

    def add(P, Q):
        x1, y1, z1, t1 = P
        x2, y2, z2, t2 = Q
        a = ((y1 - x1) * (y2 - x2)) % p
        b = ((y1 + x1) * (y2 + x2)) % p
        c = (2 * t1 * t2 * d) % p
        dd = (2 * z1 * z2) % p
        e, f, g, h = (b - a) % p, (dd - c) % p, (dd + c) % p, (b + a) % p
        return ((e * f) % p, (g * h) % p, (f * g) % p, (e * h) % p)

    def scalarmult(P, n):
        R = (0, 1, 1, 0)
        Q = P
        while n > 0:
            if n & 1:
                R = add(R, Q)
            Q = add(Q, Q)
            n >>= 1
        return R

    def encode(P):
        x, y, z, _ = P
        zi = pow(z, p - 2, p)
        x = (x * zi) % p
        y = (y * zi) % p
        return (y | ((x & 1) << 255)).to_bytes(32, "little")

    by = (4 * pow(5, p - 2, p)) % p
    x2 = ((by * by - 1) * pow(d * by * by + 1, p - 2, p)) % p
    bx = pow(x2, (p + 3) // 8, p)
    if (bx * bx - x2) % p != 0:
        bx = (bx * pow(2, (p - 1) // 4, p)) % p
    if bx % 2 != 0:
        bx = p - bx
    B = (bx, by, 1, (bx * by) % p)

    h = hashlib.sha512(seed).digest()
    a = int.from_bytes(h[:32], "little")
    a &= (1 << 254) - 8
    a |= 1 << 254
    pub = encode(scalarmult(B, a))
    r = int.from_bytes(hashlib.sha512(h[32:] + message).digest(), "little") % L
    R = encode(scalarmult(B, r))
    k = int.from_bytes(hashlib.sha512(R + pub + message).digest(), "little") % L
    s = (r + k * a) % L
    return pub, R + s.to_bytes(32, "little")


def _meshcore_advert(
    seed: bytes,
    *,
    timestamp: int = 1_700_000_000,
    node_type: int = 2,
    lat: float | None = 12.3456,
    lon: float | None = -23.4567,
    name: bytes | None = b"EX-Repeater",
    route_type: int = 1,
    path: bytes = b"\xaa\xbb",
    corrupt_sig: bool = False,
) -> tuple[bytes, bytes]:
    appdata = bytearray()
    flags = node_type & 0x0F
    if lat is not None and lon is not None:
        flags |= 0x10
    if name is not None:
        flags |= 0x80
    appdata.append(flags)
    if lat is not None and lon is not None:
        appdata.extend(round(lat * 1_000_000).to_bytes(4, "little", signed=True))
        appdata.extend(round(lon * 1_000_000).to_bytes(4, "little", signed=True))
    if name is not None:
        appdata.extend(name)
    ts_bytes = timestamp.to_bytes(4, "little")
    # Compute pubkey first via empty sign so we can sign pub || ts || appdata
    pub, _ = _ed25519_sign(seed, b"")
    _, sig = _ed25519_sign(seed, pub + ts_bytes + bytes(appdata))
    if corrupt_sig:
        sig = bytes([sig[0] ^ 1]) + sig[1:]
    header = (route_type & 3) | (0x04 << 2)
    frame = bytes([header, len(path)]) + path + pub + ts_bytes + sig + bytes(appdata)
    return frame, pub


def _meshcore_grp_txt(
    message: bytes,
    *,
    timestamp: int = 1_700_000_123,
    txt_flags: int = 0x00,
    key: bytes = bytes.fromhex("8b3387e9c5cdea6ac9e5edbaa115cd72"),
    channel_hash: int | None = None,
    route_type: int = 1,
    path: bytes = b"\x12",
    corrupt_mac: bool = False,
) -> bytes:
    import hashlib
    import hmac

    ch_hash = hashlib.sha256(key).digest()[0] if channel_hash is None else channel_hash
    plain = timestamp.to_bytes(4, "little") + bytes([txt_flags]) + message
    ct = _test_aes128_ecb_encrypt(key, plain)
    mac = hmac.new(key, ct, hashlib.sha256).digest()[:2]
    if corrupt_mac:
        mac = bytes([mac[0] ^ 1, mac[1]])
    header = (route_type & 3) | (0x05 << 2)
    return bytes([header, len(path)]) + path + bytes([ch_hash]) + mac + ct


def test_crypto_test_vectors():
    """Pin primitives and test builders against NIST FIPS 197, SP 800-38A F.5.1 and RFC 8032."""
    from airsweeper import lora_body

    fips_key = bytes.fromhex("000102030405060708090a0b0c0d0e0f")
    fips_pt = bytes.fromhex("00112233445566778899aabbccddeeff")
    fips_ct = bytes.fromhex("69c4e0d86a7b0430d8cdb78070b4c55a")
    assert _test_aes128_encrypt_block(fips_key, fips_pt) == fips_ct
    assert lora_body._aes128_encrypt_block(fips_key, fips_pt) == fips_ct
    assert lora_body._aes128_decrypt_block(fips_key, fips_ct) == fips_pt

    ctr_key = bytes.fromhex("2b7e151628aed2a6abf7158809cf4f3c")
    ctr_block = bytes.fromhex("f0f1f2f3f4f5f6f7f8f9fafbfcfdfeff")
    ctr_stream = bytes.fromhex("ec8cdf7398607cb0f2d21675ea9ea1e4")
    assert _test_aes128_encrypt_block(ctr_key, ctr_block) == ctr_stream
    assert lora_body._aes128_encrypt_block(ctr_key, ctr_block) == ctr_stream

    pub, sig = _ed25519_sign(
        bytes.fromhex("9d61b19deffd5a60ba844af492ec2cc44449c5697b326919703bac031cae7f60"), b""
    )
    assert pub.hex() == "d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a"
    assert sig.hex() == (
        "e5564300c360ac729086e2cc806e828a84877f1eb8e5d974d873e06522490155"
        "5fb8821590a33bacc61e39701cf9b46bd25bf5f0595bbe24655141438e7a100b"
    )
    assert lora_body._ed25519_verify(pub, b"", sig)
    assert not lora_body._ed25519_verify(pub, b"x", sig)
    assert not lora_body._ed25519_verify(pub, b"", bytes([sig[0] ^ 1]) + sig[1:])


def test_meshtastic_default_channel_records_and_store(tmp_path):
    import sqlite3
    from contextlib import closing

    from airsweeper import listen_store

    pos_pb = (
        _pb_sfixed32(1, 123_456_700)
        + _pb_sfixed32(2, -234_567_800)
        + _pb_field(3, 0, _pb_varint(42))
        + _pb_field(15, 0, _pb_varint(18))
        + _pb_field(16, 0, _pb_varint(12345))
        + _pb_field(19, 0, _pb_varint(7))
        + _pb_field(23, 0, _pb_varint(32))
    )
    pos_frame = _meshtastic_frame(3, pos_pb, packet_id=101)
    pos_iq = np.pad(packet(list(pos_frame), 11, 250000, 0x2B, 16), 5000)
    [(kind, pos_row)] = _harvest(pos_iq, 500000, "meshtastic")
    assert kind == "positions"
    assert pos_row["format"] == "meshtastic"
    assert pos_row["latitude"] == pytest.approx(12.34567)
    assert pos_row["longitude"] == pytest.approx(-23.45678)
    assert pos_row["decoded"]["altitude_m"] == 42
    assert pos_row["decoded"]["speed_kmh"] == 18
    assert pos_row["decoded"]["course_deg"] == pytest.approx(123.45)
    assert pos_row["decoded"]["precision_bits"] == 32
    assert pos_row["decoded"]["port"] == "POSITION_APP"
    assert pos_row["decoded"]["channel"] == "LongFast"
    assert pos_row["decoded"]["frame_hex"] == pos_frame.hex()
    assert pos_row["decoded"]["parties"][0] == {
        "scheme": "meshtastic",
        "value": str(0x11223344),
        "role": "sender",
    }
    # Summary mode drops application content and positions.
    [(skind, srow)] = _harvest(pos_iq, 500000, "meshtastic", retain=False)
    assert skind == "messages" and srow["decoded"] == {}
    assert "latitude" not in srow and "longitude" not in srow

    text_frame = _meshtastic_frame(1, "Invented hello 🌍".encode(), packet_id=102)
    text_iq = np.pad(packet(list(text_frame), 11, 250000, 0x2B, 16), 5000)
    [(kind, text_row)] = _harvest(text_iq, 500000, "meshtastic")
    assert kind == "messages"
    assert text_row["decoded"]["port"] == "TEXT_MESSAGE_APP"
    assert text_row["decoded"]["text"] == "Invented hello 🌍"
    assert text_row["decoded"]["channel"] == "LongFast"

    dev_metrics = (
        _pb_field(1, 0, _pb_varint(87))
        + _pb_float(2, 4.125)
        + _pb_float(3, 12.5)
        + _pb_float(4, 2.25)
        + _pb_field(5, 0, _pb_varint(3600))
    )
    tel_dev_pb = _pb_fixed32(1, 1_700_000_000) + _pb_field(2, 2, dev_metrics)
    tel_dev_frame = _meshtastic_frame(67, tel_dev_pb, packet_id=103)
    [(kind, tel_dev_row)] = _harvest(
        np.pad(packet(list(tel_dev_frame), 11, 250000, 0x2B, 16), 5000), 500000, "meshtastic"
    )
    assert kind == "messages" and tel_dev_row["decoded"]["port"] == "TELEMETRY_APP"
    assert tel_dev_row["decoded"]["telemetry_variant"] == "device_metrics"
    dev_map = {m["name"]: (m["value"], m["unit"]) for m in tel_dev_row["decoded"]["measurements"]}
    assert dev_map["battery_level"] == (87, "%")
    assert dev_map["voltage"] == (pytest.approx(4.125), "V")
    assert dev_map["channel_utilization"] == (pytest.approx(12.5), "%")
    assert dev_map["air_util_tx"] == (pytest.approx(2.25), "%")
    assert dev_map["uptime"] == (3600, "s")

    env_metrics = _pb_float(1, 21.5) + _pb_float(2, 55.25) + _pb_float(3, 1013.25)
    tel_env_pb = _pb_field(3, 2, env_metrics)
    tel_env_frame = _meshtastic_frame(67, tel_env_pb, packet_id=104, channel_hash=0x1F)
    [(kind, tel_env_row)] = _harvest(
        np.pad(packet(list(tel_env_frame), 9, 250000, 0x2B, 16), 5000), 500000, "meshtastic"
    )
    assert kind == "messages" and tel_env_row["decoded"]["channel"] == "MediumFast"
    assert tel_env_row["decoded"]["telemetry_variant"] == "environment_metrics"
    env_map = {m["name"]: (m["value"], m["unit"]) for m in tel_env_row["decoded"]["measurements"]}
    assert env_map["temperature"] == (pytest.approx(21.5), "C")
    assert env_map["humidity"] == (pytest.approx(55.25), "%")
    assert env_map["pressure"] == (pytest.approx(1013.25), "hPa")

    user_pb = (
        _pb_field(1, 2, b"!11223344")
        + _pb_field(2, 2, b"Invented Node")
        + _pb_field(3, 2, b"INV")
        + _pb_field(5, 0, _pb_varint(9))
        + _pb_field(7, 0, _pb_varint(2))
    )
    node_frame = _meshtastic_frame(4, user_pb, packet_id=105)
    [(kind, node_row)] = _harvest(
        np.pad(packet(list(node_frame), 11, 250000, 0x2B, 16), 5000), 500000, "meshtastic"
    )
    assert kind == "messages" and node_row["decoded"]["port"] == "NODEINFO_APP"
    assert node_row["decoded"]["node_id"] == "!11223344"
    assert node_row["decoded"]["long_name"] == "Invented Node"
    assert node_row["decoded"]["short_name"] == "INV"
    assert node_row["decoded"]["hw_model"] == 9 and node_row["decoded"]["role"] == 2

    sf_pb = (
        _pb_field(1, 0, _pb_varint(9))
        + _pb_field(5, 2, b"Cached mesh alert")
        + _pb_field(6, 0, _pb_varint(777))
    )
    sf_frame = _meshtastic_frame(65, sf_pb, packet_id=106)
    [(kind, sf_row)] = _harvest(
        np.pad(packet(list(sf_frame), 11, 250000, 0x2B, 16), 5000), 500000, "meshtastic"
    )
    assert kind == "messages" and sf_row["decoded"]["port"] == "STORE_FORWARD_APP"
    assert sf_row["decoded"]["store_forward_type"] == "ROUTER_TEXT_BROADCAST"
    assert sf_row["decoded"]["text"] == "Cached mesh alert"
    assert sf_row["decoded"]["original_id"] == 777

    # All decoded Meshtastic rows persist cleanly into listen_store.
    assert "meshtastic" in listen_store.POSITION_CHECKS
    db_path = tmp_path / "mesh.db"
    with listen_store.run(db_path, {}) as (db, run_id):
        listen_store.write(
            db,
            run_id,
            tmp_path,
            [
                ("positions", pos_row),
                ("messages", text_row),
                ("messages", tel_dev_row),
                ("messages", tel_env_row),
                ("messages", node_row),
                ("messages", sf_row),
            ],
            {"path": str(tmp_path / "invented.sigmf-meta")},
        )
    with closing(sqlite3.connect(db_path)) as db:
        [(lat, lon, fmt)] = db.execute(
            "SELECT latitude, longitude, format FROM positions"
        ).fetchall()
        assert (lat, lon, fmt) == (pytest.approx(12.34567), pytest.approx(-23.45678), "meshtastic")
        texts = {r[0] for r in db.execute("SELECT text FROM messages WHERE text IS NOT NULL")}
        assert texts == {"Invented hello 🌍", "Cached mesh alert"}


def test_meshtastic_same_hash_other_channel_and_damaged_stay_opaque():
    # Custom 16-byte key with XOR fold 0x02 (identical to AQ== default PSK), so channel_hash
    # for "LongFast" collides on 0x08. D14(b) requires keeping it opaque.
    other_key = bytes.fromhex("0102030405060708090a0b0c0d0e0f02")
    same_hash_text = _meshtastic_frame(1, b"Secret text", channel_hash=0x08, key=other_key)
    same_hash_pos = _meshtastic_frame(
        3,
        _pb_sfixed32(1, 123_456_700) + _pb_sfixed32(2, -234_567_800),
        channel_hash=0x08,
        key=other_key,
        packet_id=202,
    )
    # Non-default channel hash with default key: hash mismatch must not decrypt.
    wrong_hash = _meshtastic_frame(1, b"Not default hash", channel_hash=0x42)
    # Default key + default hash but invalid UTF-8 text.
    bad_utf8 = _meshtastic_frame(1, b"\xff\xfe\x80", packet_id=203)
    # Default key + default hash but out-of-range latitude (95 deg).
    bad_pos = _meshtastic_frame(3, _pb_sfixed32(1, 950_000_000) + _pb_sfixed32(2, 0), packet_id=204)
    # Default key + default hash but unsupported private port (256).
    private_port = _meshtastic_frame(256, b"opaque private", packet_id=205)
    # Default key + default hash with trailing garbage after valid Data protobuf.
    trailing = _meshtastic_frame(
        1,
        b"",
        packet_id=206,
        raw_data_pb=_pb_field(1, 0, _pb_varint(1)) + _pb_field(2, 2, b"ok") + b"\xff\xff",
    )
    # Default key + default hash with NaN telemetry float.
    nan_tel = _meshtastic_frame(67, _pb_field(2, 2, _pb_float(2, float("nan"))), packet_id=207)

    for frame in (
        same_hash_text,
        same_hash_pos,
        wrong_hash,
        bad_utf8,
        bad_pos,
        private_port,
        trailing,
        nan_tel,
    ):
        iq = np.pad(packet(list(frame), 11, 250000, 0x2B, 16), 5000)
        [(kind, row)] = _harvest(iq, 500000, "meshtastic")
        assert kind == "messages"
        decoded = row["decoded"]
        assert decoded["network"] == "meshtastic"
        assert decoded["source"] == 0x11223344
        assert {
            "port",
            "portnum",
            "text",
            "channel",
            "frame_hex",
            "position_format",
            "measurements",
            "long_name",
        }.isdisjoint(decoded)

    # Pure noise produces no Meshtastic frames.
    rng = np.random.default_rng(1475)
    noise = (rng.normal(size=120_000) + 1j * rng.normal(size=120_000)).astype("c8") * 0.01
    assert not _harvest(noise, 500000, "meshtastic")


def test_meshtastic_telemetry_drops_only_out_of_range_measurements():
    # Mains-powered node with no battery sensor: battery 101, voltage -0.001, two valid
    # percentages and uptime. Voltage is dropped; the remaining measurements are kept.
    dev_partial = (
        _pb_field(1, 0, _pb_varint(101))
        + _pb_float(2, -0.001)
        + _pb_float(3, 14.5)
        + _pb_float(4, 1.75)
        + _pb_field(5, 0, _pb_varint(7200))
    )
    frame = _meshtastic_frame(67, _pb_field(2, 2, dev_partial), packet_id=250)
    [(kind, row)] = _harvest(
        np.pad(packet(list(frame), 11, 250000, 0x2B, 16), 5000), 500000, "meshtastic"
    )
    assert kind == "messages" and row["decoded"]["port"] == "TELEMETRY_APP"
    assert row["decoded"]["telemetry_variant"] == "device_metrics"
    kept = {m["name"]: (m["value"], m["unit"]) for m in row["decoded"]["measurements"]}
    assert "voltage" not in kept
    assert kept == {
        "battery_level": (101, "%"),
        "channel_utilization": (pytest.approx(14.5), "%"),
        "air_util_tx": (pytest.approx(1.75), "%"),
        "uptime": (7200, "s"),
    }

    # Environment metrics follow the same rule: drop only the out-of-range value.
    env_partial = _pb_float(1, 22.5) + _pb_float(2, -5.0) + _pb_float(3, 1009.5)
    env_frame = _meshtastic_frame(67, _pb_field(3, 2, env_partial), packet_id=251)
    [(kind, env_row)] = _harvest(
        np.pad(packet(list(env_frame), 11, 250000, 0x2B, 16), 5000), 500000, "meshtastic"
    )
    assert kind == "messages" and env_row["decoded"]["port"] == "TELEMETRY_APP"
    env_kept = {m["name"]: (m["value"], m["unit"]) for m in env_row["decoded"]["measurements"]}
    assert "humidity" not in env_kept
    assert env_kept == {
        "temperature": (pytest.approx(22.5), "C"),
        "pressure": (pytest.approx(1009.5), "hPa"),
    }

    # Records whose values are all out of range, or that carry non-finite floats, stay unread.
    all_bad_dev = _meshtastic_frame(
        67,
        _pb_field(2, 2, _pb_field(1, 0, _pb_varint(250)) + _pb_float(2, -0.001)),
        packet_id=252,
    )
    all_bad_env = _meshtastic_frame(
        67,
        _pb_field(3, 2, _pb_float(1, 250.0) + _pb_float(2, -5.0)),
        packet_id=253,
    )
    nan_with_good = _meshtastic_frame(
        67,
        _pb_field(2, 2, _pb_field(1, 0, _pb_varint(90)) + _pb_float(2, float("inf"))),
        packet_id=254,
    )
    for bad in (all_bad_dev, all_bad_env, nan_with_good):
        [(kind, bad_row)] = _harvest(
            np.pad(packet(list(bad), 11, 250000, 0x2B, 16), 5000), 500000, "meshtastic"
        )
        assert kind == "messages"
        assert {"port", "measurements", "telemetry_variant", "frame_hex"}.isdisjoint(
            bad_row["decoded"]
        )


def test_meshcore_advert_and_public_channel_and_store(tmp_path):
    import sqlite3
    from contextlib import closing

    from airsweeper import listen_store

    seed = bytes.fromhex("9d61b19deffd5a60ba844af492ec2cc44449c5697b326919703bac031cae7f60")
    advert_frame, pub = _meshcore_advert(seed, lat=12.3456, lon=-23.4567, name=b"EX-Repeater")
    advert_iq = np.pad(packet(list(advert_frame), 8, 62500, 0x12, 16), 5000)
    [(kind, adv_row)] = _harvest(advert_iq, 125000, "meshcore")
    assert kind == "positions"
    assert adv_row["check"] == "LoRa PHY CRC-16 and Ed25519"
    assert adv_row["format"] == "meshcore"
    assert adv_row["latitude"] == pytest.approx(12.3456)
    assert adv_row["longitude"] == pytest.approx(-23.4567)
    decoded = adv_row["decoded"]
    assert decoded["network"] == "meshcore"
    assert decoded["route_type"] == "flood"
    assert decoded["payload_type"] == "advert"
    assert decoded["path_hops"] == 2
    assert decoded["node_type"] == "repeater"
    assert decoded["advert_flags"] == 0x92
    assert decoded["has_location"] and decoded["has_name"]
    assert not decoded["has_feature1"] and not decoded["has_feature2"]
    assert decoded["node_name"] == "EX-Repeater"
    assert decoded["public_key"] == pub.hex()
    assert decoded["frame_hex"] == advert_frame.hex()
    assert decoded["parties"] == [{"scheme": "meshcore", "value": pub.hex(), "role": "sender"}]

    # Summary mode drops ADVERT content and position.
    [(skind, srow)] = _harvest(advert_iq, 125000, "meshcore", retain=False)
    assert skind == "messages" and srow["decoded"] == {} and "latitude" not in srow

    # ADVERT without location emits a message with node_name, pubkey and frame_hex.
    name_only, _ = _meshcore_advert(seed, lat=None, lon=None, name=b"EX-Chat", node_type=1)
    [(kind, name_row)] = _harvest(
        np.pad(packet(list(name_only), 8, 62500, 0x12, 16), 5000), 125000, "meshcore"
    )
    assert kind == "messages"
    assert name_row["check"] == "LoRa PHY CRC-16 and Ed25519"
    assert name_row["decoded"]["node_name"] == "EX-Chat"
    assert name_row["decoded"]["public_key"] == pub.hex()
    assert name_row["decoded"]["frame_hex"] == name_only.hex()
    assert "position_format" not in name_row["decoded"]

    # #Public group text decodes with published key, MAC check and valid UTF-8.
    pub_txt = _meshcore_grp_txt(b"EX-Node: hello public mesh")
    pub_iq = np.pad(packet(list(pub_txt), 8, 62500, 0x12, 16), 5000)
    [(kind, txt_row)] = _harvest(pub_iq, 125000, "meshcore")
    assert kind == "messages"
    assert txt_row["check"] == "LoRa PHY CRC-16"
    assert txt_row["decoded"]["network"] == "meshcore"
    assert txt_row["decoded"]["payload_type"] == "grp_txt"
    assert txt_row["decoded"]["channel_hash"] == 0x11
    assert txt_row["decoded"]["channel"] == "Public"
    assert txt_row["decoded"]["text"] == "EX-Node: hello public mesh"
    assert txt_row["decoded"]["frame_hex"] == pub_txt.hex()
    assert "parties" not in txt_row["decoded"]

    assert "meshcore" in listen_store.POSITION_CHECKS
    db_path = tmp_path / "meshcore.db"
    with listen_store.run(db_path, {}) as (db, run_id):
        listen_store.write(
            db,
            run_id,
            tmp_path,
            [("positions", adv_row), ("messages", name_row), ("messages", txt_row)],
            {"path": str(tmp_path / "invented.sigmf-meta")},
        )
    with closing(sqlite3.connect(db_path)) as db:
        [(lat, lon, fmt)] = db.execute(
            "SELECT latitude, longitude, format FROM positions"
        ).fetchall()
        assert (lat, lon, fmt) == (pytest.approx(12.3456), pytest.approx(-23.4567), "meshcore")
        [(stored_text,)] = db.execute("SELECT text FROM messages WHERE text IS NOT NULL").fetchall()
        assert stored_text == "EX-Node: hello public mesh"


def test_meshcore_path_keeps_clear_fields_without_ciphertext(tmp_path):
    import json
    import sqlite3
    from contextlib import closing

    from airsweeper import listen_store

    header = 2 | (0x08 << 2)  # direct route, PATH payload, v1
    dest_source_mac = bytes([0x01, 0x02, 0xAA, 0xBB])
    ciphertext = b"invented-returned-path-ciphertext"
    frame = bytes([header, 0x00]) + dest_source_mac + ciphertext
    iq = np.pad(packet(list(frame), 8, 62500, 0x12, 16), 5000)
    [(kind, row)] = _harvest(iq, 125000, "meshcore")
    assert kind == "messages"
    decoded = row["decoded"]
    assert decoded["payload_type"] == "path"
    assert decoded["destination_hash"] == "01"
    assert decoded["source_hash"] == "02"
    assert decoded["cipher_mac"] == "aabb"
    assert "frame_hex" not in decoded
    assert ciphertext.hex() not in repr(row)

    db_path = tmp_path / "meshcore-path.db"
    with listen_store.run(db_path, {}) as (db, run_id):
        listen_store.write(
            db,
            run_id,
            tmp_path,
            [(kind, row)],
            {"path": str(tmp_path / "invented.sigmf-meta")},
        )
    with closing(sqlite3.connect(db_path)) as db:
        [(raw, fields)] = db.execute("SELECT raw, fields FROM messages").fetchall()
    assert raw is None
    assert "frame_hex" not in fields and ciphertext.hex() not in fields
    stored = json.loads(fields)
    assert stored["decoded"]["cipher_mac"] == "aabb"
    assert stored["decoded"]["destination_hash"] == "01"
    assert stored["decoded"]["source_hash"] == "02"


def test_meshcore_same_hash_private_damaged_and_noise():
    import hashlib

    seed = bytes.fromhex("9d61b19deffd5a60ba844af492ec2cc44449c5697b326919703bac031cae7f60")
    # Damaged Ed25519 signature on ADVERT must not promote position, name or party.
    bad_sig, _ = _meshcore_advert(seed, corrupt_sig=True)
    [(kind, row)] = _harvest(
        np.pad(packet(list(bad_sig), 8, 62500, 0x12, 16), 5000), 125000, "meshcore"
    )
    assert kind == "messages"
    assert row["check"] == "LoRa PHY CRC-16"
    assert {"node_name", "public_key", "parties", "position_format"}.isdisjoint(row["decoded"])

    # Invalid coordinates on signed ADVERT must not emit a position.
    bad_loc, _ = _meshcore_advert(seed, lat=95.0, lon=0.0, name=b"EX-BadLoc")
    [(kind, row)] = _harvest(
        np.pad(packet(list(bad_loc), 8, 62500, 0x12, 16), 5000), 125000, "meshcore"
    )
    assert kind == "messages" and "position_format" not in row["decoded"]

    # Find another 16-byte key with the same SHA-256 first byte 0x11 as #Public.
    other_key = next(
        k for i in range(10000) if hashlib.sha256(k := i.to_bytes(16, "big")).digest()[0] == 0x11
    )
    same_hash_private = _meshcore_grp_txt(b"EX-Private: secret", key=other_key, channel_hash=0x11)
    bad_mac = _meshcore_grp_txt(b"EX-Node: damaged", corrupt_mac=True)
    bad_utf8 = _meshcore_grp_txt(b"\xff\xfe\x80")
    bad_type = _meshcore_grp_txt(b"EX-Node: wrong type", txt_flags=0x04)
    for frame in (same_hash_private, bad_mac, bad_utf8, bad_type):
        [(kind, row)] = _harvest(
            np.pad(packet(list(frame), 8, 62500, 0x12, 16), 5000), 125000, "meshcore"
        )
        assert kind == "messages"
        assert row["decoded"]["payload_type"] == "grp_txt"
        assert {"text", "channel", "frame_hex"}.isdisjoint(row["decoded"])

    # Noise produces no MeshCore frames.
    rng = np.random.default_rng(1476)
    noise = (rng.normal(size=80_000) + 1j * rng.normal(size=80_000)).astype("c8") * 0.01
    assert not _harvest(noise, 125000, "meshcore")


def test_generic_lora_sf5_retains_frame_hex_without_inventing_meaning(monkeypatch):
    from airsweeper.synth import lora

    sf5_body = bytes.fromhex("e0 01 11 22 33 44") + b"invented"
    sf5_iq = np.pad(packet(list(sf5_body), 5, 125000, 0x12), 5000)
    [(kind, row)] = _harvest(sf5_iq, 250000, "lora")
    assert kind == "messages" and row["check"] == "LoRa PHY CRC-16"
    decoded = row["decoded"]
    assert decoded["frame_hex"] == sf5_body.hex()
    assert decoded["factor"] == 5 and decoded["sync"] is None
    assert decoded["bandwidth_hz"] == 125000 and decoded["coding_rate"] == "4/5"
    assert decoded["payload_bytes"] == len(sf5_body) and decoded["payload_checked"]
    assert decoded["profile_hint"] == "lora"
    assert decoded["network"] == "superlink"
    assert decoded["mctrl"] == 0xE0 and decoded["dctrl"] == 0x01
    assert decoded["address"] == "11223344696e" and decoded["source"] == "11223344696e"
    assert decoded["parties"] == [{"scheme": "mac", "value": "11223344696e", "role": "sender"}]
    assert {"device_address", "text"}.isdisjoint(decoded)

    # Summary mode drops frame_hex.
    [(skind, srow)] = _harvest(sf5_iq, 250000, "lora", retain=False)
    assert skind == "messages" and srow["decoded"] == {}

    # Generic SF7 non-APRS frame also retains frame_hex when CRC passes.
    sf7_body = b"GENERIC-SF7-CLEAR"
    [(kind, sf7_row)] = _harvest(
        np.pad(packet(list(sf7_body), 7, 125000, 0x12), 5000), 250000, "lora"
    )
    assert kind == "messages" and sf7_row["decoded"]["frame_hex"] == sf7_body.hex()

    # Damaged PHY CRC on SF5 does not retain frame_hex.
    checksum = lora._checksum
    monkeypatch.setattr(lora, "_checksum", lambda data: [v ^ 1 for v in checksum(data)])
    bad_iq = np.pad(packet(list(sf5_body), 5, 125000, 0x12), 5000)
    [(kind, bad_row)] = _harvest(bad_iq, 250000, "lora")
    assert kind == "messages" and not bad_row["decoded"]["payload_checked"]
    assert "frame_hex" not in bad_row["decoded"]

    # Noise produces no generic LoRa frames.
    rng = np.random.default_rng(1477)
    noise = (rng.normal(size=80_000) + 1j * rng.normal(size=80_000)).astype("c8") * 0.01
    assert not _harvest(noise, 250000, "lora")


def test_mesh_viewer_fields_advertised():
    from airsweeper.viewer import fields

    assert {"port", "channel", "long_name", "short_name", "telemetry_variant"} <= set(
        fields.NAMED["meshtastic"]
    )
    assert {"route_type", "payload_type", "path_hops", "node_name", "public_key", "channel"} <= set(
        fields.NAMED["meshcore"]
    )
    assert {"frame_hex", "body_hex", "text"}.isdisjoint(fields.KNOWN)


def test_listen_cli_saves_mesh_positions(tmp_path):
    import sqlite3
    from contextlib import closing

    from scipy.signal import resample_poly

    from airsweeper import cli
    from airsweeper.synth.scene import write_scene
    from tests.test_listen_channel import _aprs_burst

    seed = bytes.fromhex("9d61b19deffd5a60ba844af492ec2cc44449c5697b326919703bac031cae7f60")
    pos_pb = _pb_sfixed32(1, 123_456_700) + _pb_sfixed32(2, -234_567_800)
    mesh_frame = _meshtastic_frame(3, pos_pb, packet_id=301)
    mesh_iq = np.pad(packet(list(mesh_frame), 11, 250000, 0x2B, 16), 5000).astype("c8")
    adv_frame, _ = _meshcore_advert(seed, lat=11.25, lon=-22.5, name=b"EX-CLI")
    adv_burst = resample_poly(packet(list(adv_frame), 8, 62500, 0x12, 16), 2, 1)
    adv_iq = np.pad(adv_burst, 10000).astype("c8")
    lora_aprs_body = b"<\xff\x01TEST-1>APRS:!0015.00S/00030.00E>invented"
    lora_aprs_burst = resample_poly(packet(list(lora_aprs_body), 7, 125000, 0x12), 2, 1)
    lora_aprs_iq = np.pad(lora_aprs_burst, 10000).astype("c8")
    ax25_aprs_iq = _aprs_burst("ax25")

    for mode, iq, rate, expected_fmt, expected_lat, expected_check in (
        ("lora", lora_aprs_iq, 500000, "aprs", -0.25, "LoRa PHY CRC-16"),
        ("meshtastic", mesh_iq, 500000, "meshtastic", 12.34567, "LoRa PHY CRC-16"),
        ("meshcore", adv_iq, 250000, "meshcore", 11.25, "LoRa PHY CRC-16 and Ed25519"),
        ("ax25", ax25_aprs_iq, 48000, "aprs", 0.0, "AX.25 FCS"),
    ):
        work = tmp_path / mode
        write_scene(work / "recordings", "scene", iq, 869_525_000, rate)
        db_path = work / "db" / "listen.db"
        assert (
            cli.main(
                [
                    "listen",
                    "869.525",
                    "--mode",
                    mode,
                    "--data",
                    str(work),
                    "--out",
                    str(work / "out"),
                    "--database",
                    str(db_path),
                    "--save-data",
                ]
            )
            == 0
        )
        with closing(sqlite3.connect(db_path)) as db:
            [(lat, fmt, check_kind)] = db.execute(
                "SELECT p.latitude, p.format, m.check_kind "
                "FROM positions p JOIN messages m ON m.id = p.message"
            ).fetchall()
            assert fmt == expected_fmt
            assert lat == pytest.approx(expected_lat)
            assert check_kind == expected_check


def test_lorawan_unknown_version_withholds_fopts_and_aprs_motion_persists(tmp_path):
    import json
    import sqlite3
    from contextlib import closing

    from airsweeper import listen_store

    # In LoRaWAN 1.1 these FOpts bytes are encrypted. The sync word and MHDR do
    # not identify a version, and 0x02/02 05 01 only resemble 1.0.4 commands.
    frames = (
        (bytes.fromhex("40 01 02 03 04 01 08 00 02 01 02 03 04"), "uplink", 1),
        (bytes.fromhex("60 01 02 03 04 03 08 00 02 05 01 00 00 00 00"), "downlink", 3),
    )
    rows = []
    for frame, direction, options in frames:
        [(kind, row)] = _harvest(
            np.pad(packet(list(frame), 7, 125000, 0x34, 16), 5000), 250000, "lorawan"
        )
        assert kind == "messages"
        decoded = row["decoded"]
        assert decoded["direction"] == direction and decoded["options_bytes"] == options
        assert "fopts" not in decoded and "frame_hex" not in decoded
        assert frame.hex() not in repr(row)
        rows.append(("messages", row))

    body = b"<\xff\x01TEST-1>APRS:!0015.00S/00030.00E>123/045"
    [(kind, pos_row)] = _harvest(np.pad(packet(list(body), 7, 125000, 18), 5000), 250000, "lora")
    assert kind == "positions" and pos_row["format"] == "aprs"
    decoded = pos_row["decoded"]
    assert decoded["speed_knots"] == 45 and decoded["speed_kmh"] == pytest.approx(83.34)
    assert decoded["course"] == 123 and decoded["course_deg"] == 123
    assert decoded["frame_hex"] == body.hex()

    db_path = tmp_path / "fopts-aprs.db"
    with listen_store.run(db_path, {}) as (db, run_id):
        listen_store.write(
            db,
            run_id,
            tmp_path,
            [rows[0], ("positions", pos_row)],
            {"path": str(tmp_path / "invented.sigmf-meta")},
        )
    with closing(sqlite3.connect(db_path)) as db:
        [(raw, fields)] = db.execute(
            "SELECT raw, fields FROM messages WHERE protocol='lorawan'"
        ).fetchall()
        assert raw is None
        assert "fopts" not in json.loads(fields)["decoded"]
        [(speed, course, fmt)] = db.execute(
            "SELECT speed, course, format FROM positions"
        ).fetchall()
        assert (speed, course, fmt) == (pytest.approx(83.34), 123, "aprs")


def test_meshtastic_unishox2_uuid_text_keeps_hyphens():
    # Unishox2 UUID template encoding must restore separators after 8, 12, 16
    # and 20 hex digits as the upstream decoder does.
    payload = bytes.fromhex("918048d159e26af37bc048d159e26af37bc0")
    frame = _meshtastic_frame(7, payload, packet_id=401)
    iq = np.pad(packet(list(frame), 7, 250000, 0x2B, 16), 5000)
    [(kind, row)] = _harvest(iq, 500000, "meshtastic")
    assert kind == "messages"
    assert row["decoded"]["text"] == "01234567-89ab-cdef-0123-456789abcdef"
    assert row["decoded"]["frame_hex"] == frame.hex()


def test_meshtastic_public_ports_psk_aliases_and_telemetry(tmp_path):
    import sqlite3
    from contextlib import closing

    from airsweeper import listen_store

    default_key = bytes.fromhex("d4f1bb3a20290759f0bcffabcf4e6901")

    def plain_frame(port, payload, channel_hash):
        data_pb = _pb_field(1, 0, _pb_varint(port)) + _pb_field(2, 2, payload)
        header = (
            (0xFFFFFFFF).to_bytes(4, "little")
            + (0x11223344).to_bytes(4, "little")
            + (7).to_bytes(4, "little")
            + bytes([0x63, channel_hash, 0, 0])
        )
        return header + data_pb

    # PSK=0 (plaintext, name hash) and 1-byte PSK alias 0x02.
    longfast = 0x0A
    psk2_key = default_key[:15] + bytes([0x02])
    psk2_hash = 0x0B  # xorHash("LongFast") ^ xorHash(default_key with last byte 0x02)
    psk0 = plain_frame(10, b"detection event", longfast)
    psk2 = _meshtastic_frame(1, b"alias two", key=psk2_key, channel_hash=psk2_hash, packet_id=8)
    rows = []
    for frame, want in ((psk0, "detection event"), (psk2, "alias two")):
        iq = np.pad(packet(list(frame), 7, 250000, 0x2B, 16), 5000)
        [(kind, row)] = _harvest(iq, 500000, "meshtastic")
        assert kind == "messages" and row["decoded"]["text"] == want
        assert row["decoded"]["key_source"] == "default"
        assert row["decoded"]["frame_hex"] == frame.hex()
        rows.append((kind, row))

    rd = (
        _pb_field(1, 5, (1).to_bytes(4, "little"))
        + _pb_field(2, 0, _pb_varint(5))
        + _pb_field(3, 5, (2).to_bytes(4, "little"))
        + _pb_field(4, 0, _pb_varint(6))
    )
    waypoint = (
        _pb_field(1, 0, _pb_varint(7))
        + _pb_sfixed32(2, 123_456_700)
        + _pb_sfixed32(3, -234_567_800)
        + _pb_field(6, 2, b"EX-Waypoint")
    )
    neighbor = _pb_field(1, 0, _pb_varint(0x1234)) + _pb_field(
        4, 2, _pb_field(1, 0, _pb_varint(0x5678)) + _pb_float(2, 6.5)
    )
    map_report = (
        _pb_field(1, 2, b"EX-Node")
        + _pb_sfixed32(9, 123_456_700)
        + _pb_sfixed32(10, -234_567_800)
        + _pb_field(11, 0, _pb_varint(42))
    )
    lat_i, lon_i, alt_i = 123_456, -234_567, 4250
    cayenne = (
        bytes([1, 103])
        + (215).to_bytes(2, "big", signed=True)
        + bytes([1, 104, 110])
        + bytes([1, 136])
        + lat_i.to_bytes(3, "big", signed=True)
        + lon_i.to_bytes(3, "big", signed=True)
        + alt_i.to_bytes(3, "big", signed=True)
    )
    cases = (
        (5, _pb_field(1, 2, rd) + _pb_field(3, 0, _pb_varint(1)), "routing"),
        (7, bytes.fromhex("85e7d3c87d2e6bcf8dbd69f4a1ff41"), "text"),
        (8, waypoint, "waypoint"),
        (
            34,
            _pb_field(1, 0, _pb_varint(2))
            + _pb_field(2, 0, _pb_varint(3))
            + _pb_field(3, 0, _pb_varint(100)),
            "pax",
        ),
        (66, b"range test", "text"),
        (70, rd, "traceroute"),
        (71, neighbor, "neighbor"),
        (73, map_report, "map"),
        (77, cayenne, "cayenne"),
    )
    for index, (port, payload, label) in enumerate(cases, 1):
        frame = _meshtastic_frame(port, payload, packet_id=100 + index)
        iq = np.pad(packet(list(frame), 7, 250000, 0x2B, 16), 5000)
        [(kind, row)] = _harvest(iq, 500000, "meshtastic")
        decoded = row["decoded"]
        assert decoded["frame_hex"] == frame.hex()
        if label == "routing":
            assert decoded["route_request"]["snr_towards"] == [5]
            assert decoded["error_reason"] == 1 and decoded["error_name"] == "NO_ROUTE"
        elif label == "text":
            assert decoded["text"] in ("Invented compressed text", "range test")
        elif label == "waypoint":
            assert decoded["waypoint_id"] == 7 and decoded["name"] == "EX-Waypoint"
            assert kind == "positions" and row["format"] == "meshtastic"
        elif label == "pax":
            assert (decoded["wifi"], decoded["ble"], decoded["uptime"]) == (2, 3, 100)
        elif label == "traceroute":
            assert decoded["route"] == [1] and decoded["route_back"] == [2]
            assert decoded["snr_towards"] == [5] and decoded["snr_back"] == [6]
        elif label == "neighbor":
            assert decoded["node_id"] == 0x1234
            assert decoded["neighbors"] == [{"node_id": 0x5678, "snr": 6.5}]
        elif label == "map":
            assert decoded["long_name"] == "EX-Node" and decoded["altitude_m"] == 42
            assert kind == "positions" and row["format"] == "meshtastic"
        elif label == "cayenne":
            values = {m["name"]: m["value"] for m in decoded["measurements"]}
            assert values["temperature_1"] == 21.5
            assert values["relative_humidity_1"] == 55.0
            assert decoded["latitude"] == pytest.approx(12.3456)
            assert decoded["longitude"] == pytest.approx(-23.4567)
            assert decoded["altitude_m"] == 42.5
            assert kind == "positions" and row["format"] == "meshtastic"
        rows.append((kind, row))

    # Unknown protobuf fields are skipped by wire type without losing the known message.
    unknown = (
        _pb_field(1, 0, _pb_varint(1))
        + _pb_field(2, 2, b"known text")
        + _pb_field(80, 0, _pb_varint(9))
        + _pb_field(81, 1, b"12345678")
        + _pb_field(82, 2, b"ignored")
        + _pb_field(83, 5, b"1234")
    )
    frame = _meshtastic_frame(1, b"", packet_id=300, raw_data_pb=unknown)
    [(kind, row)] = _harvest(
        np.pad(packet(list(frame), 7, 250000, 0x2B, 16), 5000), 500000, "meshtastic"
    )
    assert kind == "messages" and row["decoded"]["text"] == "known text"
    assert row["decoded"]["frame_hex"] == frame.hex()
    rows.append((kind, row))

    # Every environment measurement is emitted, including repeated one-wire values.
    env = b""
    for num in range(1, 23):
        if num in (7, 13, 21):
            env += _pb_field(num, 0, _pb_varint(10))
        else:
            env += _pb_float(num, float(num))
    env += _pb_float(23, 20.0) + _pb_float(23, 21.0)
    for num in range(24, 40):
        env += _pb_float(num, float(num))
    env += _pb_field(40, 0, _pb_varint(7)) + _pb_float(41, 12.5)
    frame = _meshtastic_frame(67, _pb_field(3, 2, env), packet_id=301)
    [(kind, tel_row)] = _harvest(
        np.pad(packet(list(frame), 7, 250000, 0x2B, 16), 5000), 500000, "meshtastic"
    )
    assert kind == "messages" and tel_row["decoded"]["telemetry_variant"] == "environment_metrics"
    names = [m["name"] for m in tel_row["decoded"]["measurements"]]
    assert len(names) == 42
    assert names.count("one_wire_temperature") == 1 and "one_wire_temperature_2" in names
    assert {"adc_voltage_ch0", "one_wire_temperature_ch7", "lightning_distance_km"} <= set(names)
    rows.append((kind, tel_row))

    db_path = tmp_path / "meshtastic-ports.db"
    with listen_store.run(db_path, {}) as (db, run_id):
        listen_store.write(
            db,
            run_id,
            tmp_path,
            rows,
            {"path": str(tmp_path / "invented.sigmf-meta")},
        )
    with closing(sqlite3.connect(db_path)) as db:
        stored = {r[0] for r in db.execute("SELECT text FROM messages WHERE text IS NOT NULL")}
        assert {"alias two", "known text", "Invented compressed text", "range test"} <= stored
        assert db.execute("SELECT COUNT(*) FROM positions").fetchone()[0] == 3


def test_meshcore_public_hashtag_grp_data_trace_control_ack_and_presets(tmp_path):
    import hashlib
    import hmac
    import sqlite3
    from contextlib import closing

    from airsweeper import listen_store
    from airsweeper.detectors import lora

    def grp_data_frame(plain, key, *, mac_key=None, channel_hash=None, path=b"\xaa"):
        ct = _test_aes128_ecb_encrypt(key, plain)
        mac = hmac.new(mac_key or key, ct, hashlib.sha256).digest()[:2]
        channel = hashlib.sha256(key).digest()[0] if channel_hash is None else channel_hash
        header = 1 | (0x06 << 2)
        return bytes([header, len(path)]) + path + bytes([channel]) + mac + ct

    public_plain = (0x1234).to_bytes(2, "little") + bytes([6]) + b"public"
    public_key = bytes.fromhex("8b3387e9c5cdea6ac9e5edbaa115cd72")
    public_frame = grp_data_frame(public_plain, public_key, mac_key=public_key + bytes(16))
    [(kind, row)] = _harvest(
        np.pad(packet(list(public_frame), 8, 62500, 0x12, 16), 5000), 125000, "meshcore"
    )
    assert kind == "messages"
    decoded = row["decoded"]
    assert decoded["payload_type"] == "grp_data" and decoded["channel"] == "Public"
    assert decoded["data_type"] == 0x1234 and decoded["data_len"] == 6
    assert decoded["data_hex"] == b"public".hex() and decoded["frame_hex"] == public_frame.hex()
    assert decoded["key_source"] == "default"

    hashtag_key = hashlib.sha256(b"#test").digest()[:16]
    hashtag_frame = grp_data_frame(public_plain, hashtag_key)
    [(kind, tag_row)] = _harvest(
        np.pad(packet(list(hashtag_frame), 8, 62500, 0x12, 16), 5000), 125000, "meshcore"
    )
    assert kind == "messages" and tag_row["decoded"]["channel"] == "#test"
    assert tag_row["decoded"]["data_hex"] == b"public".hex()
    assert tag_row["decoded"]["frame_hex"] == hashtag_frame.hex()

    # Unknown key with the same channel hash stays opaque.
    other_key = bytes.fromhex("00112233445566778899aabbccddeeff")
    unknown = grp_data_frame(
        public_plain, other_key, channel_hash=hashlib.sha256(hashtag_key).digest()[0]
    )
    [(kind, hidden)] = _harvest(
        np.pad(packet(list(unknown), 8, 62500, 0x12, 16), 5000), 125000, "meshcore"
    )
    assert kind == "messages"
    assert {"channel", "data_type", "data_hex", "frame_hex", "key_source"}.isdisjoint(
        hidden["decoded"]
    )

    # Trace, control, ACK and regional USA (SF7 / 62.5 kHz) preset.
    trace = (
        bytes([1 | (0x09 << 2), 0x00])
        + bytes([0x11, 0x22, 0x33, 0x44, 0x55, 0x66, 0x77, 0x88, 0x01])
        + b"\xaa\xbb"
    )
    control = bytes([1 | (0x0B << 2), 0x00, 0x80, 0x04]) + (0x11223344).to_bytes(4, "little")
    ack = bytes([1 | (0x03 << 2), 0x00, 0x01, 0x02, 0x03, 0x04])
    usa = grp_data_frame(public_plain, hashtag_key)
    # Rebuild the USA frame with the SF7 preset settings; the payload itself is unchanged.
    rows = []
    parsed_rows = []
    for frame, sf, bw, rate in (
        (trace, 8, 62500, 125000),
        (control, 8, 62500, 125000),
        (ack, 8, 62500, 125000),
        (usa, 7, 62500, 125000),
    ):
        iq = np.pad(packet(list(frame), sf, bw, 0x12, 16), 5000)
        [(kind, parsed)] = _harvest(iq, rate, "meshcore")
        assert kind == "messages"
        assert parsed["decoded"]["frame_hex"] == frame.hex()
        rows.append((kind, parsed))
        parsed_rows.append(parsed)
    trace_row, control_row, ack_row, usa_row = parsed_rows
    assert trace_row["decoded"]["payload_type"] == "trace"
    assert trace_row["decoded"]["trace_tag"] == 0x44332211
    assert trace_row["decoded"]["auth_code"] == 0x88776655
    assert trace_row["decoded"]["trace_path_hash_size"] == 2
    assert trace_row["decoded"]["trace_path_hex"] == "aabb"
    assert control_row["decoded"]["control_type"] == "NODE_DISCOVER_REQ"
    assert control_row["decoded"]["type_filter"] == 4
    assert control_row["decoded"]["tag"] == 0x11223344
    assert ack_row["decoded"]["ack_checksum"] == 0x04030201
    assert usa_row["decoded"]["profile_hint"] == "meshcore"
    assert usa_row["decoded"]["payload_type"] == "grp_data"
    assert usa_row["decoded"]["channel"] == "#test"
    assert lora._network(910_525_000, 62_500, 7, {0x12}) == "meshcore"

    db_path = tmp_path / "meshcore-new.db"
    with listen_store.run(db_path, {}) as (db, run_id):
        listen_store.write(
            db,
            run_id,
            tmp_path,
            rows,
            {"path": str(tmp_path / "invented.sigmf-meta")},
        )
    with closing(sqlite3.connect(db_path)) as db:
        assert db.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 4
