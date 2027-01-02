"""Synthetic positive, damaged, near-miss, noise and encrypted tests for frame_hex retention."""

from __future__ import annotations

import json

import numpy as np
import pytest

from airsweeper import (
    listen_devices,
    listen_enocean,
    listen_fields,
    listen_knx,
    listen_meters,
    listen_modes,
    listen_qam_packet,
    listen_srd,
    listen_sun,
    listen_uat,
    listen_vdlreader,
    lorawan,
)
from airsweeper.listen import fusion as ysf_reader
from airsweeper.listen import nxdn as nxdn_reader
from airsweeper.listen.sync import receive
from airsweeper.synth import (
    fsk_checks as fsk_synth,
)
from airsweeper.synth import (
    fusion as ysf_synth,
)
from airsweeper.synth import (
    listen_modes as modes_tx,
)
from airsweeper.synth import (
    lora as lora_synth,
)
from airsweeper.synth import (
    modes as modes_synth,
)
from airsweeper.synth import (
    narrow_voice as nxdn_synth,
)
from airsweeper.synth import (
    qam_packet as qam_synth,
)
from airsweeper.synth import (
    srd as srd_synth,
)
from airsweeper.synth import (
    uat as uat_synth,
)
from airsweeper.synth import (
    vdlreader as vdl_synth,
)
from airsweeper.synth.aviation import _odd_parity, _reflected_crc
from airsweeper.synth.base import bits_of
from tests.test_listen import _tool
from tests.test_vdl_acars_apps import _DOWN, _embedded
from tests.uat_frames import FIS_B_FRAME, ground_frame


def _noise(rate: int, seconds: float = 0.2, seed: int = 99) -> np.ndarray:
    rng = np.random.default_rng(seed)
    return (
        0.01
        * (
            rng.standard_normal(round(rate * seconds))
            + 1j * rng.standard_normal(round(rate * seconds))
        )
    ).astype(np.complex64)


def _is_lower_hex(value: object) -> bool:
    return (
        isinstance(value, str)
        and bool(value)
        and value == value.lower()
        and len(value) % 2 == 0
        and all(ch in "0123456789abcdef" for ch in value)
    )


def test_qam_10000_frame_hex_positive_damaged_near_miss_and_noise():
    # Positive: checked BCH(127,71) QPSK frames (clean and repaired) keep exact verified bytes.
    rng = np.random.default_rng(11)
    expected_body = rng.bytes(40)
    expected_wire = qam_synth.coded(expected_body)[:40]

    clean_wave = qam_synth.frame(np.random.default_rng(11), data=40)
    repaired_wave = qam_synth.frame(np.random.default_rng(11), data=40, errors=4, fault="crc")
    damaged_wave = qam_synth.frame(np.random.default_rng(11), data=40, errors=5, fault="crc")
    qam16_wave = qam_synth.frame(np.random.default_rng(11), data=40, qam=16)
    qam64_wave = qam_synth.frame(np.random.default_rng(11), data=40, qam=True)
    damaged_qam = qam_synth.frame(np.random.default_rng(11), data=40, qam=16, fault="crc")
    filler_wave = qam_synth.frame(np.random.default_rng(11), filler=True)

    pad = np.zeros(qam_synth.RATE // 10, np.complex64)
    iq = np.concatenate(
        [
            pad,
            clean_wave,
            pad,
            repaired_wave,
            pad,
            damaged_wave,
            pad,
            qam16_wave,
            pad,
            qam64_wave,
            pad,
            damaged_qam,
            pad,
            filler_wave,
            pad,
        ]
    ).astype(np.complex64)

    rows = list(listen_fields.packets(iq, qam_synth.RATE, "qam-10000"))
    assert [check for _, check, _ in rows] == [
        "BCH(127,71)",
        "BCH(127,71)",
        None,
        "CRC-16/X-25",
        "CRC-16/X-25",
        None,
        None,
    ]
    for _, _, row in rows[:2]:
        assert row.get("frame_hex") == expected_wire.hex(), (
            "checked QAM frame bytes are missing or changed"
        )
        assert row["data_bytes"] == 40
    for row in (rows[3][2], rows[4][2]):
        assert row.get("frame_hex") == expected_body.hex(), "uncoded CRC frame bytes changed"
        assert row["data_bytes"] == 40
    for _, _, row in (rows[2], rows[5], rows[6]):
        assert "frame_hex" not in row

    assert not list(listen_fields.packets(_noise(qam_synth.RATE, 0.5), qam_synth.RATE, "qam-10000"))
    assert not list(
        listen_qam_packet.read(_noise(qam_synth.RATE, 0.5), qam_synth.RATE, "qam-10000")
    )


def test_lorawan_clear_and_encrypted_frame_hex():
    # Positive clear join-request, rejoin-request, empty data frame, and 1.0.4 FOpts-only data frame.
    join_req = b"\x00" + bytes(range(8)) + bytes(range(8, 16)) + b"\x12\x34" + bytes(4)
    rejoin_req = b"\xc0\x00" + bytes(range(3)) + bytes(range(8, 16)) + b"\x56\x78" + bytes(4)
    empty_data = bytes.fromhex("40 01 02 03 04 00 08 00 01 02 03 04")
    fopts_only = bytes.fromhex("60 01 02 03 04 03 08 00 02 05 01 00 00 00 00")

    for frame in (join_req, rejoin_req, empty_data):
        item = lorawan.public(frame)
        assert item.get("frame_hex") == frame.hex()
        assert _is_lower_hex(item["frame_hex"])
        assert "header_hex" in item

    # Clear 1.0.4 FOpts-only frame retains frame_hex; unknown or 1.1 version withholds it (1.1 encrypts FOpts).
    assert lorawan.public(fopts_only, mac_version="1.0.4").get("frame_hex") == fopts_only.hex()
    assert "frame_hex" not in lorawan.public(fopts_only)
    assert "frame_hex" not in lorawan.public(fopts_only, mac_version="1.1")

    # Encrypted: data frame with FRMPayload, and encrypted Join-Accept.
    encrypted_data = bytes.fromhex("40 01 02 03 04 00 08 00 01 de ad be ef 01 02 03 04")
    assert "frame_hex" not in lorawan.public(encrypted_data)
    assert "frame_hex" not in lorawan.public(encrypted_data, mac_version="1.0.4")
    join_accept = b"\x20" + bytes(range(16))
    assert lorawan.public(join_accept) == {}

    # Near-miss: unchecked downlink (no PHY CRC) must not emit frame_hex.
    downlink_empty = bytes.fromhex("60 01 02 03 04 00 08 00 01 02 03 04")
    assert "frame_hex" not in lorawan.public(downlink_empty, checked=False)

    # Damaged & RF round-trip through listen_devices.packets (lorawan mode).
    iq = np.pad(lora_synth.packet(list(join_req), 7, 125000, 52), 5000)
    [(_, check, row, _, _)] = listen_devices.packets(iq, 250000, "lorawan")
    assert check == "LoRa PHY CRC-16" and row.get("frame_hex") == join_req.hex()
    assert not list(listen_devices.packets(_noise(250000, 0.2), 250000, "lorawan"))
    assert lorawan.public(join_req[:-1]) == {}


def test_vdl2_clear_frame_hex():
    address = bytes.fromhex("04007084 100040b5")
    xid = address + bytes.fromhex("bf 82 80 0004 03 02 0000")
    iso = address + bytes.fromhex("00 10 07 00 81 0d 01 10 1c 0011 0000 0100 0100") + b"TEST"
    ready = address + b"\x21"
    acars = _embedded("INVENTED", label="Q0")

    frames = (xid, iso, ready, acars)
    rows = list(listen_vdlreader.read(vdl_synth.burst(*frames), vdl_synth.RATE))
    assert [row.get("frame_hex") for _, _, row in rows] == [frame.hex() for frame in frames]
    assert rows[-1][2]["text"] == "INVENTED"

    # Damaged, near-miss (truncated), and noise produce no rows.
    assert not list(listen_vdlreader.read(vdl_synth.burst(xid, bad_fcs=True), vdl_synth.RATE))
    assert not list(listen_vdlreader.read(vdl_synth.burst(xid)[:400], vdl_synth.RATE))
    assert not list(listen_vdlreader.read(_noise(vdl_synth.RATE, 0.2), vdl_synth.RATE))


@pytest.mark.parametrize("state", ["missing", "failed", "ambiguous", "protected", "fragment"])
def test_vdl2_opaque_envelope_frame_hex(tmp_path, monkeypatch, state):
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setenv("AIRSWEEPER_DECODER_DIR", str(tmp_path / "missing"))
    text = "OHMAVEVTVA=="
    if state == "failed":
        _tool(tmp_path, "decode_acars_apps", "raise SystemExit(1)")
    elif state in {"ambiguous", "protected"}:
        report = {"err": 1} if state == "ambiguous" else {"protected": True, "text": "DISCARD"}
        _tool(
            tmp_path,
            "decode_acars_apps",
            f"print({text!r}); print({json.dumps({'ohma': report})!r})",
        )
    if state == "fragment":
        body = _odd_parity(f"2.TEST1A\x15H11\x02M01AZZ0001{text}\x17".encode())
        frame = _DOWN + b"\x00\xff\xff\x01" + body + _reflected_crc(body, 0, invert=False) + b"\x7f"
    else:
        frame = _embedded(text)
    [(_, check, row)] = listen_vdlreader.read(vdl_synth.burst(frame), vdl_synth.RATE)
    assert check == "VDL2 header, RS and AVLC FCS and ARINC 618 odd parity and CRC-16/KERMIT"
    assert row["type"] == "ACARS" and row["label"] == "H1"
    assert not {"text", "frame_hex", "application", "ohma"} & row.keys()


def test_uat_adsb_reserved_and_uplink_frame_hex():
    # Every Reed-Solomon-verified frame keeps its corrected bytes, including reserved layouts.
    basic = uat_synth.aircraft(fix=False, errors=2)
    reserved = uat_synth.aircraft(kind=31, fix=False)
    uplink = ground_frame(FIS_B_FRAME, errors=3)

    rows = [
        list(listen_uat.read(wave, uat_synth.RATE, "uat")) for wave in (basic, reserved, uplink)
    ]
    assert all(len(group) == 1 for group in rows)
    basic_row, reserved_row, uplink_row = (group[0][2] for group in rows)
    assert basic_row["frame_hex"] == (b"\0\x01\x02\x03" + bytes(14)).hex()
    assert reserved_row["payload_type"] == 31
    assert "latitude" not in reserved_row
    assert reserved_row["frame_hex"] == (bytes([0xF8, 1, 2, 3]) + bytes(30)).hex()
    assert uplink_row["frame_hex"] == FIS_B_FRAME.hex()
    assert uplink_row["variant"] == "fis-b"

    # Damaged, near-miss (truncated), and noise.
    assert not list(listen_uat.read(uat_synth.aircraft(errors=10), uat_synth.RATE, "uat"))
    assert not list(listen_uat.read(uat_synth.ground(errors=13), uat_synth.RATE, "uat"))
    assert not list(listen_uat.read(uat_synth.ground()[:-1000], uat_synth.RATE, "uat"))
    assert not list(listen_uat.read(_noise(uat_synth.RATE, 0.002), uat_synth.RATE, "uat"))


def test_knx_rf_clear_and_data_secure_frame_hex():
    # Positive: clear GroupValueWrite (APCI 0x0080) and GroupValueRead (APCI 0x0000) both keep frame_hex.
    write_block = bytes.fromhex("94 1234 5678 60 0080 01")
    read_block = bytes.fromhex("94 1234 5678 e0 0000")
    # Encrypted: KNX Data Secure (EN 50090-3-4, data TPCI + APCI 0x03F1).
    secure_block = bytes.fromhex("94 1234 5678 e0 03f1 10 010203040506 aa bb cc dd")

    for block in (write_block, read_block):
        iq = np.pad(srd_synth.knx(block=block), 6000)
        [(_, check, row)] = listen_meters.read(iq, 524288, "knx-rf")
        assert check == "EN 13757 CRC-16"
        expected = bytes([9 + len(block), 0x44, 0xFF, 0x03, 1, 2, 3, 4, 5, 6]) + block
        assert row.get("frame_hex") == expected.hex()
        assert row["header_hex"] == expected[:18].hex()

    # Encrypted KNX Data Secure frame keeps link header fields, never frame_hex.
    secure_data = bytes([9 + len(secure_block), 0x44, 0xFF, 0x03, 1, 2, 3, 4, 5, 6]) + secure_block
    secure_row = listen_knx.link(secure_data)
    assert secure_row and secure_row["apci"] == 0x03F1
    assert "frame_hex" not in secure_row
    assert secure_row["header_hex"] == secure_data[:18].hex()

    # Damaged, near-miss (wrong length/prefix), and noise.
    assert not list(listen_meters.read(np.pad(srd_synth.knx(bad=True), 6000), 524288, "knx-rf"))
    assert listen_knx.link(secure_data[:-1]) is None
    assert not list(listen_meters.read(_noise(524288, 0.05), 524288, "knx-rf"))


def test_sun_fsk_6lowpan_first_fragment_retains_frame_hex():
    # RFC 4944 section 5.3 first fragment of a 306-byte IPv6 datagram: FRAG1
    # dispatch 0xC1 with datagram_size 306 (0x132) starts c1 32.
    mac = (
        (0xA801).to_bytes(2, "little")
        + b"\x37\x34\x12\x78\x56\xcd\xab\x34\x12"
        + bytes.fromhex("c1 32 34 12")
        + bytes(79)
    )
    assert len(mac) == 94
    wave = srd_synth.zigbee_burst(np.random.default_rng(15), 35000, 0x904E, checked=True, mac=mac)
    [(_, check, row)] = listen_meters.read(np.pad(wave, 8000), 800000, "zigbee-subghz")
    assert check == "PSDU CRC-16/KERMIT"
    assert {"nwk", "aps", "transport_key", "key_source"}.isdisjoint(row)
    assert row["frame_hex"] == mac.hex()


def test_sun_fsk_clear_and_secured_frame_hex():
    # Positive: unsecured 2015 data frame and legacy immediate ACK both retain frame_hex.
    unsecured = bytes.fromhex("41 aa 37 3412 0200 0600 803f") + b"INVENTED"
    ack = bytes.fromhex("02 00 37")
    # Encrypted: IEEE 802.15.4 Security Enabled bit set (control & 8, security_level 5 = ENC-MIC-32).
    secured = bytes.fromhex("49 98 11 1234 5678 4200 0d 01020304 03") + bytes(12)

    rng = np.random.default_rng(14)
    for mac, want_hex in ((unsecured, unsecured.hex()), (secured, None)):
        wave = srd_synth.zigbee_burst(rng, 35000, 0x904E, checked=True, mac=mac)
        [(_, check, row)] = listen_meters.read(np.pad(wave, 8000), 800000, "zigbee-subghz")
        assert check == "PSDU CRC-16/KERMIT"
        assert row.get("frame_hex") == want_hex
        assert "header_hex" in row
    assert listen_sun.header(ack + bytes(2)).get("frame_hex") == ack.hex()

    # Damaged, near-miss (invalid MAC frame control), and noise.
    bad_wave = srd_synth.zigbee_burst(rng, 35000, 0x904E, checked=True, mac=unsecured, bad=True)
    assert not list(listen_meters.read(np.pad(bad_wave, 8000), 800000, "zigbee-subghz"))
    assert listen_sun.header(bytes.fromhex("07 00 01 00 00")) == {}
    assert not list(listen_meters.read(_noise(800000, 0.05), 800000, "zigbee-subghz"))


@pytest.mark.parametrize(
    ("mode", "baud"),
    [
        ("fsk-24100", 24100),
        ("fsk-9600-crc8", 9600),
        ("manchester-15625-crc10", 15625),
        ("manchester-16000-crc8", 16000),
    ],
)
def test_fsk_checks_emit_frame_hex_alongside_content(mode, baud):
    wave = np.pad(fsk_synth.packet(np.random.default_rng(12), baud), 10000)
    [(_, check, row)] = listen_srd.read(wave, fsk_synth.RATE, mode)
    assert check and row.get("content")
    assert _is_lower_hex(row.get("frame_hex"))
    raw = bytes.fromhex(row["frame_hex"])
    assert len(raw) == (row["frame_bits"] + 7) // 8

    # Damaged, near-miss (truncated), and noise.
    bad = np.pad(fsk_synth.packet(np.random.default_rng(12), baud, bad=True), 10000)
    assert not list(listen_srd.read(bad, fsk_synth.RATE, mode))
    assert not list(listen_srd.read(wave[: round(0.054 * fsk_synth.RATE)], fsk_synth.RATE, mode))
    assert not list(listen_srd.read(_noise(fsk_synth.RATE, 0.2), fsk_synth.RATE, mode))


def test_e9ca_encrypted_homematic_ip_omits_frame_hex():
    pair = bytes(range(6))
    iq = np.concatenate(
        [
            np.pad(srd_synth.homematic_ip(pair), 6000),
            np.pad(srd_synth.homematic_ip(pair, reply=True), 6000),
            np.pad(srd_synth.e9ca(np.random.default_rng(4)), 6000),
            np.pad(srd_synth.homematic_ip(pair, bad=True), 6000),
        ]
    )
    rows = [row for _, check, row in listen_fields.packets(iq, 240000, "e9ca") if check]
    assert len(rows) == 3
    encrypted_row, reply_row, generic_row = rows
    assert encrypted_row["type"] == "Homematic IP" and encrypted_row["body_encrypted"] is True
    assert not {"frame_hex", "body_hex", "check_hex"} & encrypted_row.keys()
    assert reply_row["type"] == "Homematic IP" and _is_lower_hex(reply_row.get("frame_hex"))
    assert _is_lower_hex(generic_row.get("frame_hex"))
    assert not list(listen_fields.packets(_noise(240000, 0.2), 240000, "e9ca"))


def test_nxdn_encrypted_frames_keep_clear_header_hex():
    # Positive clear data packet keeps frame_hex and data_hex.
    clear_rows = [row for _, row in nxdn_reader.frames(receive(nxdn_synth.packet(short=True)))]
    assert len(clear_rows) == 2
    assert all(_is_lower_hex(row.get("frame_hex")) for row in clear_rows)
    assert clear_rows[1]["type"] == "data-packet" and clear_rows[1].get("data_hex")

    # NXDN 15-bit LFSR (cipher_type 1) is a weak scrambler, not unknown-key encryption.
    for short in (True, False):
        weak_rows = [
            row for _, row in nxdn_reader.frames(receive(nxdn_synth.packet(short=short, cipher=1)))
        ]
        assert len(weak_rows) == 2
        assert weak_rows[0]["protection"] == "scrambled" and weak_rows[0]["encrypted"] is False
        assert "frame_hex" in weak_rows[0]
        assert weak_rows[1]["type"] == "data-packet" and "data_hex" in weak_rows[1]

    # Strong NXDN encryption (cipher_type 2/3) keeps clear header bytes, not the payload.
    for cipher in (2, 3):
        for short in (True, False):
            enc_rows = [
                row
                for _, row in nxdn_reader.frames(
                    receive(nxdn_synth.packet(short=short, cipher=cipher))
                )
            ]
            assert len(enc_rows) == 1
            header = enc_rows[0]
            assert header["encrypted"] is True and header["protection"] == "encrypted"
            assert header["header_only"] is True
            assert _is_lower_hex(header.get("header_hex"))
            assert not {"frame_hex", "data_hex", "text"} & header.keys()

    # Weak scrambled voice-call keeps its clear header bytes; strong encryption omits them.
    weak_voice = nxdn_reader._fields(bytes([1, 0, 32, 0, 21, 0, 23, 0x40, 0, 0]))
    assert weak_voice and weak_voice["cipher_type"] == 1
    assert weak_voice["protection"] == "scrambled" and weak_voice["encrypted"] is False
    assert "frame_hex" in weak_voice and "header_only" not in weak_voice
    for cipher, mask in ((2, 0x80), (3, 0xC0)):
        enc_voice = nxdn_reader._fields(bytes([1, 0, 32, 0, 21, 0, 23, mask, 0, 0]))
        assert enc_voice and enc_voice["cipher_type"] == cipher
        assert enc_voice["protection"] == "encrypted" and enc_voice["encrypted"] is True
        assert enc_voice["header_only"] is True and _is_lower_hex(enc_voice.get("header_hex"))
        assert "frame_hex" not in enc_voice
        projected = listen_fields.clear_headers(enc_voice)
        assert projected["header_only"] is True
        assert projected["header_hex"] == enc_voice["header_hex"]
        assert not {"frame_hex", "text"} & projected.keys()
        visible = list(
            listen_fields._visible("nxdn-data", [(0.0, "LICH parity and FACCH CRC", enc_voice)])
        )
        assert len(visible) == 1 and visible[0][2] == enc_voice

    # Weak dPMR/NXDN call-options keep frame_hex; strong encryption keeps only header_hex.
    weak_scch_raw = (((3 << 23) | (1 << 7)) << 7).to_bytes(4, "big")
    weak_scch = nxdn_reader._scch(weak_scch_raw)
    assert weak_scch and weak_scch["protection"] == "scrambled"
    assert weak_scch["protected_voice"] is False and "frame_hex" in weak_scch
    for cipher in (2, 3):
        enc_scch_raw = (((3 << 23) | (cipher << 7)) << 7).to_bytes(4, "big")
        enc_scch = nxdn_reader._scch(enc_scch_raw)
        assert enc_scch and enc_scch["protected_voice"] is True
        assert enc_scch["protection"] == "encrypted" and enc_scch["header_only"] is True
        assert _is_lower_hex(enc_scch.get("header_hex"))
        assert "frame_hex" not in enc_scch

    # Damaged, near-miss (reordered blocks -> no data-packet), and noise.
    assert (
        len(
            [
                row
                for _, row in nxdn_reader.frames(
                    receive(nxdn_synth.packet(short=True, damage=True))
                )
            ]
        )
        == 1
    )
    assert (
        len(
            [
                row
                for _, row in nxdn_reader.frames(
                    receive(nxdn_synth.packet(short=True, reorder=True))
                )
            ]
        )
        == 1
    )
    assert not list(nxdn_reader.frames(receive(_noise(48000, 0.2))))


def test_enocean_and_modes_and_ysf_clear_frame_hex():
    # EnOcean: clear 4BS keeps frame_hex; encrypted SEC (0x30) and SEC_ENCAPS (0x31) get no rows / no frame_hex.
    [(_, check, erp)] = listen_enocean.read(np.pad(srd_synth.erp1(), 4000), 500000, "enocean")
    assert check == "ERP1 CRC-8" and _is_lower_hex(erp.get("frame_hex"))
    for rorg in (0x30, 0x31):
        assert not list(
            listen_enocean.read(np.pad(srd_synth.erp1(rorg=rorg), 4000), 500000, "enocean")
        )
    assert not list(listen_enocean.read(np.pad(srd_synth.erp1(bad=True), 4000), 500000, "enocean"))
    assert not list(listen_enocean.read(_noise(500000, 0.05), 500000, "enocean"))

    # Mode S: DF 11 (direct), DF 0/4/5/16/20/21 (AP), DF 17 all carry lowercase frame_hex; DF 11 PI omits it.
    addr = modes_synth.AIRCRAFT[0]
    all_call = modes_synth._acquisition(addr)
    pi_call = modes_synth._frame(all_call[:32], 17)
    ap_frames = [
        modes_synth._frame(
            bits_of(((df << 27) | 0x98) << (56 if df >= 16 else 0), 88 if df >= 16 else 32), addr
        )
        for df in (0, 4, 5, 16, 20, 21)
    ]
    squitter = modes_tx.squitter(0, address=addr)
    wave = modes_tx.traffic(all_call, pi_call, *ap_frames, squitter)
    mode_rows = list(listen_modes.read(wave, 4_000_000, "mode-s"))
    assert [row[2]["df"] for row in mode_rows] == [11, 11, 0, 4, 5, 16, 20, 21, 17]
    assert _is_lower_hex(mode_rows[0][2].get("frame_hex"))
    assert "frame_hex" not in mode_rows[1][2]  # PI overlay
    for row in mode_rows[2:]:
        assert _is_lower_hex(row[2].get("frame_hex"))
    assert not list(listen_modes.read(_noise(4_000_000, 0.002), 4_000_000, "mode-s"))

    # YSF Data FR: checked clear data-fr frames carry both frame_hex and data_hex.
    names = b"GROUP     TEST      DOWN      UP        "
    data_iq = ysf_synth.channel(
        ysf_synth.frame(0, names, mode=1, last=1),
        ysf_synth.frame(1, b"A    B    C    D    " + b"1" * 20, mode=1, last=1),
    )
    ysf_rows = [fields for _, fields in ysf_reader.frames(data_iq)]
    assert len(ysf_rows) == 2
    assert all(_is_lower_hex(row.get("frame_hex")) for row in ysf_rows)
    assert ysf_rows[1].get("data_hex") == (b"1" * 20).hex()
    assert not list(
        ysf_reader.frames(ysf_synth.channel(ysf_synth.frame(0, names[:10], damage=True)))
    )
    assert not list(ysf_reader.frames(_noise(48000, 0.2)))


def _packet_events(raw, decoder, rate):
    from types import SimpleNamespace

    from airsweeper.harvest import events
    from airsweeper.sigmf import Meta

    meta = Meta("generated", "cf32_le", rate, 440_000_000, 0, "2026-01-01T00:00:00Z", "gen")
    channel = SimpleNamespace(
        times=[SimpleNamespace(start=0.0)],
        candidate=SimpleNamespace(centre_hz=440_000_000, width_hz=12_500, snr_db=20.0),
        iq=np.zeros(1, np.complex64),
        rate_hz=rate,
        seconds=1.0,
    )
    return events.packet_events(meta, channel, decoder, True, raw)


def _store_events(tmp_path, name, events):
    import json

    from airsweeper import listen_search, listen_store

    path = tmp_path / f"{name}.db"
    recording = {
        "path": str(tmp_path / f"{name}.sigmf-meta"),
        "start": "2026-01-01T00:00:00+00:00",
        "hz": 440_000_000,
        "fs": 48_000,
        "seconds": 1.0,
    }
    with listen_store.run(path, {}) as (db, run):
        listen_store.write(db, run, tmp_path, events, recording)
        messages = [row[0] for row in db.execute("SELECT raw FROM messages WHERE passed=1")]
        observations = [json.loads(row[10]) for row in listen_search._rows(db, "observations")]
    return messages, observations


def test_clear_frame_hex_ac2_message_readers_persist_raw(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from airsweeper import (
        listen_dgps,
        listen_paging,
        listen_sensors,
        listen_sondes,
        listen_space,
    )
    from airsweeper.synth import paging
    from airsweeper.synth.timebeacons import dgps_bits, msk_iq
    from tests.test_listen_inmarsat import _bulletin

    events = []
    events += _packet_events(
        list(listen_dgps.read(msk_iq(dgps_bits(), 6400, 100), 6400, "dgps")),
        "packet-dgps",
        6400,
    )
    events += _packet_events(
        listen_paging.read(paging.adjacent_pages(0), paging.RATE, "pocsag")[0],
        "packet-pocsag",
        paging.RATE,
    )
    report = (
        b'{"model":"Citroen","mic":"CHECKSUM","id":1,"pressure_kPa":215,"codes":"{24}16cd85"}\n'
    )
    monkeypatch.setattr(
        listen_sensors,
        "run_program",
        lambda *args, **kwargs: SimpleNamespace(stdout=report),
    )
    events += _packet_events(
        list(listen_sensors.read(np.ones(10000, complex), 250000, "sensor-rtl433")),
        "packet-sensor-rtl433",
        250000,
    )
    sonde = next(
        listen_sondes.records(
            b'deadbeef\n{"type":"RS41","id":"TEST","frame":1,"lat":1.0,"lon":2.0,"sats":8}\n',
            "rs41",
        )
    )
    events += _packet_events([(0.0, "block CRC", sonde)], "packet-rs41", 48000)
    inmarsat = list(
        listen_space.signalling(_bulletin().ljust(640, b"\0"), "inmarsat-c", certainty="decoded")
    )
    events += _packet_events(
        [(0.0, "Fletcher-16", row) for row in inmarsat], "packet-inmarsat-c", 12000
    )

    assert all(item.get("decoded", item).get("frame_hex") for _, item in events)
    messages, _ = _store_events(tmp_path, "messages", events)
    assert len(messages) == len(events)
    assert all(raw is not None and raw for raw in messages)


def test_clear_frame_hex_ac2_broadcast_observations_raw(tmp_path, monkeypatch):
    from airsweeper.harvest import decode, parse
    from airsweeper.synth.scene import write_scene
    from tests.test_broadcast_reader import _dab_signal, _gsm_signal
    from tests.test_harvest_broadcast import _FM_CENTRE, _rds_signal

    cases = []
    with monkeypatch.context() as mp:
        iq, rate = _rds_signal(mp)
        cases.append(("rds", iq, rate, _FM_CENTRE, 180_000, "metadata-rds"))
    with monkeypatch.context() as mp:
        iq, rate = _dab_signal(mp)
        cases.append(("dab", iq, rate, 200_000_000, 1_650_000, "metadata-dab"))
    iq, rate = _gsm_signal(tones=5)
    cases.append(("gsm", iq, rate, 938_000_000, 180_000, "metadata-gsm"))

    for name, iq, rate, centre, width, decoder in cases:
        folder = tmp_path / name
        meta = write_scene(folder, "signal", iq, centre, rate)
        requests = parse([f"{centre}:{width}:{decoder}"])
        work = decode.Work(folder / "signal.sigmf-meta", meta, requests, 0, False, folder, True)
        rows, errors, _, _ = decode.scan(work, None)
        assert not errors
        observations = [
            item
            for row in rows.values()
            for kind, item in row.output
            if kind == "observations" and item.get("passed") is True
        ]
        assert observations
        assert all(item.get("frame_hex") for item in observations)
        _, docs = _store_events(tmp_path, name, [("observations", item) for item in observations])
        assert docs and all(doc.get("raw") for doc in docs), name


def test_recording_noise_bounds_promote_and_stop_on_long_captures():
    from airsweeper import (
        listen_802154,
        listen_ble,
        listen_dect,
        listen_dgps,
        listen_ermes,
        listen_inmarsat,
        listen_meters,
        listen_timebeacons,
    )
    from airsweeper.detectors.base import Context
    from airsweeper.synth.timebeacons import clock_iq, dgps_bits, msk_iq
    from tests.test_clear_payload_readers import (
        _ble_frame,
        _dect_train,
        _ermes_batch,
        _wp_frame,
    )
    from tests.test_listen_meters import _wize_ld_frame
    from tests.test_listen_timebeacons import _MINUTES

    short = Context(0, 4_000_000, 1.0)
    long = Context(0, 4_000_000, 1e12)

    def certainty(rows):
        return [row[2]["certainty"] for row in rows]

    ad = b"\x03\x09QA"
    iq, _ = _ble_frame(38, ad)
    assert certainty(
        list(listen_ble.read(iq, 4_000_000, "ble-adv", centre_hz=2_426_000_000, context=short))
    ) == ["decoded"]
    assert certainty(
        list(listen_ble.read(iq, 4_000_000, "ble-adv", centre_hz=2_426_000_000, context=long))
    ) == ["measured"]

    iq, _ = _wp_frame(0x0002, b"\x55")
    assert certainty(list(listen_802154.read(iq, 4_000_000, "ieee802154", context=short))) == [
        "decoded"
    ]
    assert certainty(list(listen_802154.read(iq, 4_000_000, "ieee802154", context=long))) == [
        "measured"
    ]

    iq = _dect_train([(0x8E, 0x6F0F000000), (0x8E, 0x6F0F000001), (0x8E, 0x6F0F000002)])
    assert set(certainty(list(listen_dect.read(iq, 4_608_000, "dect", context=short)))) == {
        "decoded"
    }
    assert set(certainty(list(listen_dect.read(iq, 4_608_000, "dect", context=long)))) == {
        "measured"
    }

    iq = _ermes_batch(0)
    assert certainty(list(listen_ermes.read(iq, 50_000, "ermes", context=short))) == ["decoded"]
    assert certainty(list(listen_ermes.read(iq, 50_000, "ermes", context=long))) == ["measured"]

    _, iq = _wize_ld_frame(
        bytes.fromhex("54 7452 01020304 0107 20 30 07 0102 05")
        + bytes(range(1, 29))
        + bytes.fromhex("11223344 012c aabb")
    )
    assert certainty(list(listen_meters.read(iq, 48_000, "wize-ld1200", context=short))) == [
        "decoded"
    ]
    assert certainty(list(listen_meters.read(iq, 48_000, "wize-ld1200", context=long))) == [
        "measured"
    ]

    iq = clock_iq("dcf77", 4000, _MINUTES)
    assert certainty(list(listen_timebeacons.read(iq, 4000, "dcf77", context=short))) == [
        "decoded",
        "decoded",
    ]
    assert certainty(list(listen_timebeacons.read(iq, 4000, "dcf77", context=long))) == [
        "measured",
        "measured",
    ]

    iq = msk_iq(dgps_bits(), 6400, 100)
    assert set(certainty(list(listen_dgps.read(iq, 6400, "dgps", context=short)))) == {"decoded"}
    assert set(certainty(list(listen_dgps.read(iq, 6400, "dgps", context=long)))) == {"measured"}

    assert listen_inmarsat._certainty(short, 1.0) == "decoded"
    assert listen_inmarsat._certainty(long, 1.0) == "measured"
