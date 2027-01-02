"""Checked clear signalling on invented channels, without hardware or a store."""

from typing import Any

import numpy as np
from scipy.signal import resample_poly

from airsweeper import listen_fields
from airsweeper.listen import control, decode_channel, dpmr, edacs, nxdn, p25, smartnet
from airsweeper.listen.recordings import Cut, utc
from airsweeper.listen.sync import receive
from airsweeper.synth import fourfsk as tx
from airsweeper.synth import narrow_voice, trunking


def _tsbk(block, *, damage=False):
    bits = tx.hex_bits(block)
    check = tx.crc(bits, 0x1021, 16) ^ 0xFFFF ^ int(damage)
    return tx.p25_unit(7, trunking.p25_encode(np.r_[bits, tx.bits_of(check, 16)]))


def test_p25_outbound_signalling():
    # TIA-102.AABC: affiliation response, registration response, both identifier
    # updates and implicit secondary CC. 0x38 is System Service Broadcast, not SCCB.
    channel_words = (
        ((3 << 28) | (3 << 24) | (20 << 10) | 100).to_bytes(4),
        ((2 << 28) | (5 << 24) | ((8192 + 40) << 10) | 100).to_bytes(4),
    )
    parts = [
        _tsbk("a8008100310041000017"),
        _tsbk("ac002345000017000018"),
        _tsbk("b300" + channel_words[0].hex() + "0526b580"),
        _tsbk("b400" + channel_words[1].hex() + "0526b580"),
        _tsbk("b900021331270a41650b"),
        _tsbk("b8000100003400005607"),
        _tsbk("a8008200330042000019", damage=True),
        _tsbk("e8008200330042000019"),  # Protected TSBK flag, with a valid CRC.
        _tsbk("a8018200330042000019"),  # Non-standard manufacturer; not an affiliation.
    ]
    iq = tx.p25_iq(np.concatenate(parts))
    rows = [row for _, row in p25.frames(receive(iq)) if row["type"] == "tsbk"]
    assert len(rows) == 8
    aff, reg, tdma, vu, sccb, service, protected_aff, vendor = rows
    assert protected_aff["protected"] and protected_aff["message"] == "group-affiliation-response"
    assert aff.get("message") == "group-affiliation-response", "missing P25 affiliation response"
    assert (aff["global_affiliation"], aff["response"], aff["announcement_group"]) == (True, 1, 49)
    assert (aff["talkgroup"], aff["destination"]) == (65, 23)
    assert (reg["response"], reg["system"], reg["registered_id"], reg["destination"]) == (
        2,
        837,
        23,
        24,
    )
    assert tdma["slots_per_carrier"] == 2 and tdma["channel_type"] == 3
    assert vu["bandwidth_code"] == 5
    for row, ident, offset in ((tdma, 3, -250000), (vu, 2, 500000)):
        assert row["identifier"] == ident
        measures = {field["name"]: field["value"] for field in row["measurements"]}
        assert measures["spacing"] == 12500
        assert measures["transmit_offset"] == offset
        assert measures["base_frequency"] == 432_114_560
    assert (sccb["rfss"], sccb["site"]) == (2, 19)
    assert [(c["channel"], c["service_class"]) for c in sccb["channels"]] == [
        (0x3127, 10),
        (0x4165, 11),
    ]
    assert service["message"] == "system-service-broadcast" and "channels" not in service
    assert "message" not in vendor and "talkgroup" not in vendor
    assert not list(p25.frames(receive(np.random.default_rng(30).permutation(iq))))


def test_p25_clear_phase_1_voice_link():
    rng = np.random.default_rng(14)
    clear = tx.sixes(tx.hex_bits("000023000031000015"))
    protected = tx.sixes(tx.hex_bits("800023000033000017"))
    private = tx.sixes(tx.hex_bits("030025000035000019"))
    # Valid inner Hamming words alone do not establish a link. Keep them
    # valid while inserting one Reed-Solomon symbol error in a parity word.
    bad = tx.p25_voice(rng, 5, clear, 12)
    start = 112 + 288 + 3 * 184
    wire = start + 2 * (start // 70)
    bad[wire : wire + 10] ^= tx.by_rows(tx.bits_of(1, 6), tx.HAMMING_10_6, 4)
    iq = tx.p25_iq(
        np.concatenate(
            [
                tx.p25_voice(rng, 5, clear, 12),
                tx.p25_voice(rng, 5, protected, 12),
                bad,
                tx.p25_voice(rng, 5, private, 12),
            ]
        )
    )
    rows = [row for _, row in p25.frames(receive(iq)) if row["type"] == "link-control"]
    assert len(rows) == 3, "missing checked clear P25 link control"
    group, protected_group, unit = rows
    assert (group["variant"], group["source"], group["talkgroup"]) == ("ldu1", 21, 49)
    assert protected_group["protected_voice"] is True
    assert (protected_group["source"], protected_group["talkgroup"]) == (23, 51)
    assert (unit["source"], unit["destination"]) == (25, 53)


def _p25_phase_one_iq():
    # BAAA-A header uses shortened (18,6) Golay; TDULC uses full (24,12).
    # Keep the clear and otherwise valid protected headers on the same grid.
    def golay_unit(unit, payload, parity, symbol_bits):
        words = tx.reed_solomon(tx.sixes(tx.hex_bits(payload)), parity, 6, 0x43)
        if symbol_bits == 12:
            words = [high << 6 | low for high, low in zip(words[::2], words[1::2], strict=True)]
        data = [tx.bits_of(tx.golay24(word), symbol_bits + 12) for word in words]
        return tx.p25_unit(unit, np.concatenate(data))

    rng = np.random.default_rng(15)
    clear = "a1b2c3d4e511223344008000000035"
    protected = "a1b2c3d4e511223344008400000036"
    ldu2 = tx.sixes(tx.hex_bits(clear[:18] + "800000"))
    protected_ldu2 = tx.sixes(tx.hex_bits(protected[:18] + "840000"))
    parts = [
        golay_unit(0, clear, 16, 6),
        golay_unit(0, protected, 16, 6),
        tx.p25_voice(rng, 10, ldu2, 8),
        tx.p25_voice(rng, 10, protected_ldu2, 8),
        golay_unit(15, "4f0000000000000037", 12, 12),
        tx.p25_unit(3, np.zeros(0, np.uint8)),
    ]
    return tx.p25_iq(np.concatenate(parts))


def test_p25_phase_1_header_clear_indication_and_termination():
    rows = [
        row for _, row in p25.frames(receive(_p25_phase_one_iq())) if row["type"] == "link-control"
    ]
    assert [row["variant"] for row in rows] == ["hdu", "hdu", "ldu2", "tdulc"]
    assert rows[0]["talkgroup"] == 53 and rows[1]["protected_voice"] is True
    assert rows[1]["talkgroup"] == 54 and rows[3]["source"] == 55
    assert rows[3]["message"] == "call-termination"
    assert all("frame_hex" not in row for row in rows[:3])


def test_nxdn_advertised_direct_frequency():
    # TS 1-A Channel Access Information: RCN=1, step code 0, base code 1.
    # TS 1-E VCALL_ASSGN and DCALL_ASSGN have separate outbound and inbound FNs.
    site = bytes.fromhex("180001020000000000000084000000000000")
    voice = bytes.fromhex("0400200015001742012301fe")
    data = bytes.fromhex("0e00800016001842012401ff")
    service = bytes.fromhex("19000102038004700b")
    station = b"\x17\xc6DEMO-X"
    logical = bytes.fromhex("180001020000000000000000000000000000")
    words = [site, voice, data, service, station, logical, voice]

    def read(iq):
        return [row for _, row in nxdn.frames(receive(iq))]

    iq = narrow_voice.cac(words, 2400)
    rows = read(iq)
    direct = [row for row in rows if row.get("addressing") == "direct-frequency" and "grant" in row]
    assert len(direct) == 2, "missing advertised NXDN direct frequency grants"
    assert [
        (r["type"], r["outbound_frequency_number"], r["inbound_frequency_number"]) for r in direct
    ] == [
        ("VCALL_ASSGN", 291, 510),
        ("DCALL_ASSGN", 292, 511),
    ]
    assert not any("channel" in r for r in direct)
    assert rows[-1]["channel"] == 0x201  # Logical layout: the low ten bits of 0x4201.
    srv = next(row for row in rows if row["type"] == "SRV_INFO")
    assert (srv["location_id"], srv["service_information"], srv["restriction_information"]) == (
        258,
        896,
        0x04700B,
    )
    assert next(row for row in rows if row["type"] == "DST_ID_INFO")["station_id"] == "DEMO-X"
    assert not read(narrow_voice.cac(words, 2400, damage=True))
    assert not read(np.random.default_rng(31).permutation(iq))


def _nxdn_window_iq():
    site = bytes.fromhex("180001020000000000000084000000000000")
    logical = bytes.fromhex("180001020000000000000000000000000000")
    voice = bytes.fromhex("0400200015001742012301fe")
    iq = np.zeros(9 * 48_000, np.complex64)
    for second, message, damage in (
        (2.23, site, False),
        (4.20, voice, False),  # Just inside the two-second validity period.
        (4.34, logical, True),  # A bad update must not reset the addressing mode.
        (4.48, voice, False),  # Expired, in the next owning window.
        (8.10, voice, False),  # Expired even when the site is outside the FFT window.
        (8.24, logical, False),
        (8.38, voice, False),
    ):
        first = round(second * 48_000)
        burst = narrow_voice.cac([message], 2400, damage=damage)
        iq[first : first + burst.size] = burst
    return iq


def test_nxdn_station_id_carries_across_replay_windows(tmp_path):
    iq = np.zeros(9 * 48_000, np.complex64)
    for second, message in (
        (3.5, bytes([0x17, 0x80 | len(b"DEMO-")]) + b"DEMO-"),
        (3.7, bytes([0x17, len(b"X-")]) + b"X-"),
        (4.3, bytes([0x17, 0x40 | len(b"1")]) + b"1"),
        (6.0, bytes([0x17, 0x40 | len(b"Z")]) + b"Z"),
    ):
        first = round(second * 48_000)
        burst = narrow_voice.cac([message], 2400)
        iq[first : first + burst.size] = burst
    rows = decode_channel(_cut(tmp_path), 440_000_000, iq, "nxdn-data", work=tmp_path).messages
    stations = [row["decoded"] for row in rows if row["decoded"].get("type") == "DST_ID_INFO"]
    complete = [row["station_id"] for row in stations if "station_id" in row]
    assert complete == ["DEMO-X-1"]
    assert stations[-1]["station_part"] == "Z"
    assert "station_id" not in stations[-1]


def test_nxdn_station_id_rejects_non_printable_segment():
    def read(messages):
        return [
            row
            for _, row in nxdn.frames(receive(narrow_voice.cac(messages, 2400)))
            if row.get("type") == "DST_ID_INFO"
        ]

    bad = read(
        [
            bytes([0x17, 0x80 | len(b"DEMO-")]) + b"DEMO-",
            bytes([0x17, len(b"\xff\xfe")]) + b"\xff\xfe",
            bytes([0x17, 0x40 | len(b"X")]) + b"X",
        ]
    )
    assert len(bad) == 3
    assert all("station_id" not in row for row in bad)
    assert bad[1]["station_hex"] == "fffe" and "station_part" not in bad[1]
    assert bad[-1]["station_part"] == "X"

    good = read(
        [
            bytes([0x17, 0x80 | len(b"DEMO-")]) + b"DEMO-",
            bytes([0x17, len(b"X-")]) + b"X-",
            bytes([0x17, 0x40 | len(b"1")]) + b"1",
        ]
    )
    assert [row["station_id"] for row in good if "station_id" in row] == ["DEMO-X-1"]


def test_nxdn_replay_preserves_addressing_across_windows(tmp_path):
    iq = _nxdn_window_iq()

    def read(samples):
        return decode_channel(
            _cut(tmp_path), 440_000_000, samples, "nxdn-data", work=tmp_path
        ).messages

    rows = read(iq)
    directs = [row for row in rows if row["decoded"].get("outbound_frequency_number") == 291]
    assert len(directs) == 3, "relaxed NXDN site context did not survive the replay windows"
    direct = directs[0]
    assert direct["passed"] and direct["check"] == "LICH parity and CAC CRC16"
    assert direct["decoded"]["inbound_frequency_number"] == 510
    assert "channel" not in direct["decoded"]
    # The burst has 800 leading samples and a 360-sample sync/LICH prefix.
    assert abs(direct["sample_offset"] - (201_600 + 800 + 360)) <= 20
    assert (
        round((utc(direct["utc"]) - _cut(tmp_path).start).total_seconds() * 48_000)
        == direct["sample_offset"]
    )
    checked = [row for row in rows if "partial_decode" not in row]
    assert [row["decoded"]["type"] for row in checked] == [
        "SITE_INFO",
        "VCALL_ASSGN",
        "VCALL_ASSGN",
        "VCALL_ASSGN",
        "SITE_INFO",
        "VCALL_ASSGN",
    ]
    # #1643 AC3: the failed CRC frame is kept as an isolated partial, not checked.
    partial = [row for row in rows if "partial_decode" in row]
    assert partial and all(row["passed"] is False and row.get("check") is None for row in partial)
    assert rows[-1]["decoded"]["channel"] == 0x201
    assert "outbound_frequency_number" not in rows[-1]["decoded"]
    assert not read(np.random.default_rng(42).permutation(iq))


def test_nxdn_only_checked_clear_short_text():
    def read(prefix, *, damage=False, cipher=0):
        payload = prefix + b"DEMO TEXT"
        bits = np.unpackbits(np.frombuffer(payload, np.uint8))
        check = tx.crc(bits, 0x04C11DB7, 32, 0xFFFFFFFF) ^ int(damage)
        body = (payload + check.to_bytes(4)).ljust(16, b"\0")
        pad = 16 - len(payload) - 4
        header = bytes([0x38, 0, 32, 0, 21, 0, 23, cipher << 6, 1, pad << 3])
        blocks = [header, b"\x39\x11" + body[:8], b"\x39\0" + body[8:]]
        parts = []
        for block in blocks:
            burst = narrow_voice._frame(block, False, False)
            burst[-144:] = 0
            parts.append(burst)
        iq = narrow_voice._iq(np.concatenate(parts), 2400)
        return [row for _, row in nxdn.frames(receive(iq))]

    header, packet = read(b"\x83\0")
    assert packet.get("text") == "DEMO TEXT", "missing checked NXDN short data text"
    assert packet["data_hex"] == b"\x83\0DEMO TEXT".hex()
    assert read(b"\x83\0", damage=True) == [header]
    weak_header, weak_packet = read(b"\x83\0", cipher=1)
    assert weak_header["protection"] == "scrambled" and weak_header["encrypted"] is False
    assert "frame_hex" in weak_header
    assert weak_packet.get("text") == "DEMO TEXT"
    (private,) = read(b"\x83\0", cipher=2)
    assert private["encrypted"] and private["protection"] == "encrypted"
    assert private["header_only"] is True and private["header_hex"]
    assert not {"content", "text", "data_hex", "frame_hex"} & private.keys()
    _, unknown = read(b"\x82\0")
    assert unknown["type"] == "data-packet" and not {"content", "text"} & unknown.keys()


def _smartnet_signalling_iq():
    # OP25 SmartNet OSWs: system/site information, affiliation, emergency
    # alarm acknowledgement and patch membership, then a private voice grant.
    idle = (0, 0, 0x2F8)
    words = [
        idle,
        (0x123, 1, 0x308),
        (0x0C00, 1, 0x320),
        (0x601F, 1, 0x30B),
        (24, 0, 0x308),
        (0x0085, 0, 0x310),
        (25, 0, 0x308),
        (0x26E8, 0, 0x30B),
        idle,
        (26, 1, 0x308),
        (0x0340, 1, 0x340),  # Not a patch option.
        (0x00A3, 1, 0x308),
        (0x000B, 1, 0x340),
        (27, 0, 0x308),
        (28, 0, 33),
        (29, 0, 0x308),
        (0x00C0, 1, 34),
        (30, 0, 0x308),
        (0x00D0, 0, 0x310),
        idle,
    ]
    encoded = [trunking.smartnet_word(*word) for word in words]
    encoded[-2][8:] = 0
    return resample_poly(trunking.gfsk(np.concatenate(encoded), 10, 36000, 2300, 0.5), 4, 3)


def test_smartnet_checked_pairs_and_parties():
    iq = _smartnet_signalling_iq()
    rows = [row for _, row in smartnet.frames(receive(iq))]
    system = next((row for row in rows if row.get("message") == "system-information"), None)
    assert system is not None, "missing checked SmartNet system information"
    assert (system["system"], system["site"], system["control_channel"]) == (291, 4, 31)
    (aff,) = [row for row in rows if row.get("message") == "affiliation"]
    assert (aff["source"], aff["talkgroup"]) == (24, 128)
    alarm = next(row for row in rows if row.get("message") == "emergency-alarm-ack")
    assert alarm["source"] == 25
    (patch,) = [row for row in rows if row.get("message") == "patch-add"]
    assert (patch["talkgroup"], patch["member_group"]) == (176, 160)
    private, group = [row for row in rows if "grant" in row]
    assert private["parties"] == [
        {"scheme": "smartnet-radio", "role": "sender", "value": "28"},
        {"scheme": "smartnet-radio", "role": "receiver", "value": "27"},
    ]
    assert group["parties"] == [
        {"scheme": "smartnet-radio", "role": "sender", "value": "29"},
        {"scheme": "smartnet-group", "role": "group", "value": "192"},
    ]
    assert not list(smartnet.frames(receive(np.random.default_rng(34).permutation(iq))))


def test_smartnet_explicit_band_plan():
    idle = (0, 0, 0x2F8)
    grant = [(23, 0, 77), (0x0040, 1, 456)]
    words = [trunking.smartnet_word(*word) for word in [idle] * 4 + grant + [idle] * 4]
    iq = resample_poly(trunking.gfsk(np.concatenate(words), 10, 36000, 2300, 0.5), 4, 3)
    assert not any("grant" in row for _, row in smartnet.frames(receive(iq)))
    rows = smartnet.frames(
        receive(iq), receive_channels=range(440, 500), transmit_channels=range(60, 90)
    )
    (row,) = [word for _, word in rows if "grant" in word]
    assert (row["source"], row["talkgroup"], row["channel"], row["transmit_channel"]) == (
        23,
        64,
        456,
        77,
    )


def test_edacs_extended_individual():
    # Extended addressing individual assignment, with 20-bit IDs and a
    # separately checked second word (the standard layout is not interchangeable).
    first = (0x10 << 23) | (1 << 21) | 0x12345
    second = (7 << 20) | 0x23456

    def signal(*, damage=False):
        bits = [tx.hex_bits("555557125555")]
        for word, bad in [(first, 0), (second, int(damage))]:
            encoded = tx.bits_of(word << 12 | (tx.cyclic(word, 28, 12, 0x1539) ^ bad), 40)
            bits.extend((encoded, 1 - encoded, encoded))
        return trunking.gfsk(np.tile(np.concatenate(bits), 7), 5, 48_000, 3000, 0.5)

    iq = signal()
    assert not any("source" in row for _, row in edacs.frames(receive(iq)))
    try:
        rows = list(edacs.frames(receive(iq), extended=True))
    except TypeError as error:
        raise AssertionError("missing EDACS extended addressing mode") from error
    grants = [row for _, row in rows if row.get("grant") == "voice-private"]
    assert grants
    for row in grants:
        assert row["variant"] == "extended" and row["digital"] and row["channel"] == 7
        assert (row["destination"], row["source"]) == (0x12345, 0x23456)
    assert not any(
        "grant" in row for _, row in edacs.frames(receive(signal(damage=True)), extended=True)
    )
    assert not list(edacs.frames(receive(np.random.default_rng(35).permutation(iq)), extended=True))


def _dpmr_copy(info, *, interleaved, poly, width, damage=False):
    check = tx.crc(info, poly, width) ^ int(damage)
    code = np.r_[info, tx.bits_of(check, width)]
    words = np.stack(
        [
            tx.bits_of(int(value) << 4 | tx.cyclic(int(value), 8, 4, 0x13), 12)
            for value in np.packbits(code)
        ]
    )
    bits = (words.T if interleaved else words).ravel()
    mask = 511
    for idx in range(len(bits)):
        bits[idx] ^= mask & 1
        mask = (mask >> 1) | (((mask ^ (mask >> 4)) & 1) << 8)
    return bits


def _dpmr_boundaries_iq(*, damage=False, message_type=0):
    # ETSI TS 102 658 table 5.4 and clauses 11.5 and 11.6.
    header = tx.hex_bits(f"{message_type:x}00002100003132000")
    ending = tx.bits_of((1 << 15) | (1 << 13) | (2 << 9) | (17 << 4), 17)
    mi = _dpmr_copy(header, interleaved=True, poly=7, width=8)
    mi_second = _dpmr_copy(header, interleaved=True, poly=7, width=8, damage=damage)
    end = _dpmr_copy(ending, interleaved=False, poly=9, width=7, damage=damage)
    return narrow_voice._iq(
        np.r_[
            tx.hex_bits("55555555555555555557ff5f75d577"),
            mi,
            tx.hex_bits("577577"),
            mi_second,
            tx.hex_bits("7ddff5"),
            end,
            end,
            tx.hex_bits("555555555555"),
        ],
        2400,
    )


def test_dpmr_duplicate_header_and_end_status():
    iq = _dpmr_boundaries_iq()
    rows = [row for _, row in dpmr.frames(receive(iq))]
    assert [row["type"] for row in rows] == ["header", "end"], "missing checked dPMR header or end"
    assert (rows[0]["source"], rows[0]["destination"], rows[0]["communications_mode"]) == (
        49,
        33,
        1,
    )
    assert (rows[1]["status"], rows[1]["ack_requested"], rows[1]["wait_code"]) == (17, True, 2)
    assert not list(dpmr.frames(receive(_dpmr_boundaries_iq(damage=True))))
    assert not list(dpmr.frames(receive(np.random.default_rng(36).permutation(iq))))


def test_dpmr_disconnect_has_no_message_information():
    header, end = [row for _, row in dpmr.frames(receive(_dpmr_boundaries_iq(message_type=2)))]
    assert (header["variant"], header["source"], header["destination"]) == (
        "disconnect-request",
        49,
        33,
    )
    assert "message_detail" not in header
    assert end["status"] == 17


def _dpmr_slow_iq(mode, slow_words):
    parts = []
    for fn, data in enumerate(slow_words):
        info = np.r_[
            tx.bits_of(fn, 2),
            tx.bits_of(10 + fn, 12),
            tx.bits_of(mode, 3),
            tx.bits_of(0, 6),
            tx.bits_of(data, 18),
        ]
        parts.extend(
            [
                tx.hex_bits("5ff77d" if fn == 0 else "577577"),
                _dpmr_copy(info, interleaved=True, poly=9, width=7),
                np.zeros(288, np.uint8),
            ]
        )
    return narrow_voice._iq(np.concatenate(parts), 2400)


def test_dpmr_slow_data_continuation_is_not_an_encoding():
    # ETSI TS 102 658 table 5.94: each byte has its own CONT bit.
    iq = _dpmr_slow_iq(1, (0x20041, 0x00142))
    rows = [row for _, row in dpmr.frames(receive(iq))]
    assert [row.get("slow_data_ends") for row in rows] == [[True, False], [False, True]]
    assert all("content" not in row for row in rows)


def test_dpmr_attached_data_descriptor_without_payload_guess():
    # Table 5.95: DP=3, format=2 (free text), CONT=1, length=12.
    descriptor = (3 << 11) | (2 << 7) | (1 << 6) | 12
    for mode in (2, 3, 5):
        # Reserved high bits make the second descriptor uninterpretable.
        iq = _dpmr_slow_iq(mode, (descriptor, descriptor | (1 << 13)))
        checked, reserved = [row for _, row in dpmr.frames(receive(iq))]
        assert checked.get("attached_data") == {"format": "free-text", "ends": True, "bytes": 12}
        assert "attached_data" not in reserved and "content" not in checked


def _mpt_iq(words):
    bits = np.concatenate([tx.bits_of(word, 64) for word in words])
    tones = np.repeat(np.where(bits, 1200.0, 1800.0), 40)
    return tx.fm(1500 * np.sin(2 * np.pi * np.cumsum(tones) / 48_000), 48_000)


def _mpt_word(info):
    return info << 16 | trunking.mpt_checks(info)


def test_mpt_head_complete_ascii_only():
    # MPT 1327 HEAD+2 followed by MPT 1343 ASCII: 41 character bits in
    # the first word, then 46, so the sixth character straddles the boundary.
    head = _mpt_word(
        (1 << 47)
        | (3 << 40)
        | (21 << 27)
        | (1 << 26)
        | (1 << 23)
        | (1 << 22)
        | (1 << 20)
        | (4 << 13)
        | 23
    )
    text = "DEMO MESSAGE"
    payload = 0
    for char in text:
        payload = (payload << 7) | ord(char)
    payload <<= 3
    lead = _mpt_word((1 << 46) | (3 << 43) | (1 << 42) | (payload >> 46))
    body = _mpt_word(payload & ((1 << 46) - 1))
    control = trunking.mpt_system_word(41)
    capture = _mpt_iq(
        [control, head, lead, body, control, head, lead, body ^ 1, control, head, lead]
    )
    rows = [row for _, _, row in listen_fields.narrow(capture, 48_000, "mpt")]
    decoded = [row for row in rows if row.get("text") == text]
    assert len(decoded) == 1, "missing complete checked MPT short data text"
    assert decoded[0]["control_system"] == 41 and decoded[0]["message"] == "HEAD"
    assert decoded[0]["assembled_words"] == 2
    assert sum(row.get("message") == "HEAD" for row in rows) == 3
    shuffled = np.random.default_rng(37).permutation(capture)
    assert not list(listen_fields.narrow(shuffled, 48_000, "mpt"))


def _cut(folder, name="demo"):
    return Cut(
        folder / name,
        utc("2025-01-01T00:00:00Z"),
        48000,
        440_000_000,
        48000,
        "ci8",
        128,
        0,
        None,
        (),
    )


def _m17_address(name):
    return tx.base40(name).to_bytes(6)


def _m17_iq(kind=0x25, meta=None, *, damage=False):
    if meta is None:
        meta = bytes.fromhex("00e12b00000000000005dd049000")
    raw = _m17_address("DEMO1") + _m17_address("DEMO2") + kind.to_bytes(2) + meta
    bits = np.unpackbits(np.frombuffer(raw, np.uint8))
    check = tx.crc(bits, 0x5935, 16, 0xFFFF) ^ int(damage)
    lsf = tx.m17_code(np.r_[bits, tx.bits_of(check, 16)], [1, *[1, 0, 1, 1] * 15])
    wire = np.r_[
        np.tile(tx.hex_bits("77"), 48), tx.m17_frame("55F7", lsf), np.tile(tx.hex_bits("555D"), 24)
    ]
    return tx.four_level(wire, 10, 48_000, 800.0, tx.rrc_taps(10, 0.5, 12))


def test_m17_clear_meta_reaches_position_batch(tmp_path):
    # M17 2.2: type 1 is GNSS, type 2 is Extended Callsign. The latter
    # identifies the originator without replacing the repeater in the LSF.
    def read(iq):
        return decode_channel(_cut(tmp_path), 440_000_000, iq, "m17-data", work=tmp_path)

    iq = _m17_iq()
    (position,) = read(iq).positions
    assert position.get("altitude_m") == 250.5, "missing checked M17 GNSS altitude"
    assert (position["course_deg"], position["speed_kmh"]) == (299, 36.5)
    assert position["passed"] and position["check"] == "LSF CRC16"
    gnss_without_velocity = bytes.fromhex("00812b00000000000005dd049000")
    (invalid,) = read(_m17_iq(meta=gnss_without_velocity)).positions
    assert not {"altitude_m", "speed_kmh", "course_deg"}.intersection(invalid)
    extended = _m17_address("ORIG1") + _m17_address("DEMORELAY") + bytes(2)
    (clear,) = read(_m17_iq(0x45, extended)).messages
    assert (clear["decoded"]["originator"], clear["decoded"]["reflector"]) == ("ORIG1", "DEMORELAY")
    assert clear["decoded"]["source"] == "DEMO2"
    private = read(_m17_iq(0x4D, extended))
    assert not private.positions and not any(
        "originator" in row["decoded"] for row in private.messages
    )
    assert not read(_m17_iq(damage=True)).positions
    assert not read(np.random.default_rng(39).permutation(iq)).messages


def test_replay_checked_boundary_labels(tmp_path):
    rows = decode_channel(
        _cut(tmp_path), 440_000_000, _p25_phase_one_iq(), "p25-data", work=tmp_path
    ).messages
    links = [row for row in rows if row["decoded"]["type"] == "link-control"]
    assert [row["check"] for row in links] == [
        "NID BCH, Golay and Reed-Solomon",
        "NID BCH, Golay and Reed-Solomon",
        "NID BCH, Hamming and Reed-Solomon",
        "NID BCH, Golay and Reed-Solomon",
    ], "P25 voice link check must include inner and outer parity"
    assert all(row["passed"] for row in links)

    rows = decode_channel(
        _cut(tmp_path), 440_000_000, _dpmr_boundaries_iq(), "dpmr-data", work=tmp_path
    ).messages
    assert [(row["decoded"]["type"], row["check"]) for row in rows] == [
        ("header", "paired MI Hamming and CRC8"),
        ("end", "paired END Hamming and CRC7"),
    ], "dPMR boundary checks are not payload CCH checks"
    assert all(row["passed"] for row in rows)


def test_mpt_sith_fragment_requires_marker_and_all_word_checks():
    # MPT 1327 5.8.12: two appended data words, user data ends at bit 13
    # of the second word. Bit 14 is the required marker; the rest is zero.
    start = trunking.mpt_system_word(41, data_channel=True)
    header = _mpt_word(
        (1 << 47) | (23 << 37) | (1 << 26) | (5 << 23) | (3 << 21) | (13 << 13) | (2 << 7)
    )
    first = _mpt_word(0x12345)
    body = (0x629 << 35) | (1 << 34)
    parts = [
        start,
        header,
        first,
        _mpt_word(body),
        start,
        header,
        first,
        _mpt_word(body) ^ 1,
        start,
        header,
        first,
        _mpt_word(body ^ 1),
    ]
    rows = [row for _, _, row in listen_fields.narrow(_mpt_iq(parts), 48_000, "mpt")]
    assert [row.get("assembled_words") for row in rows if row["message"] == "SITH"] == [
        2,
        None,
        None,
    ]
    assert all("content" not in row for row in rows)


def test_mpt_sith_marker_at_word_boundary():
    # LASTBIT=48 puts the marker in a separate word, with no user bits in it.
    start = trunking.mpt_system_word(41, data_channel=True)
    base = (1 << 47) | (23 << 37) | (1 << 26) | (5 << 23) | (3 << 21)
    header = _mpt_word(base | (48 << 13) | (2 << 7))
    marker = _mpt_word(1 << 46)
    full = _mpt_word(0x12345)
    parts = [start, header, full, marker, start, header, full, marker ^ 1, start, header, marker]
    rows = [r for _, _, r in listen_fields.narrow(_mpt_iq(parts), 48_000, "mpt")]
    assert [row.get("assembled_words") for row in rows if row["message"] == "SITH"] == [
        2,
        None,
        None,
    ]


def test_mpt_status_ahoy_uses_only_checked_interprefix_address():
    # MPT 1327, Status Ahoy. IDENT2=IPFIXI requires one
    # separately checked address word. An ordinary IDENT2 takes its own prefix.
    control = trunking.mpt_system_word(41)
    base = (1 << 47) | (3 << 40) | (21 << 27) | (1 << 26) | (2 << 21) | (6 << 18)
    ahoy = _mpt_word(base | (8189 << 5) | 17)
    common = _mpt_word(base | (29 << 5) | 18)
    extension = _mpt_word((7 << 13) | 23)
    parts = [control, ahoy, extension, control, ahoy, extension ^ 1, control, common]
    rows = [r for _, _, r in listen_fields.narrow(_mpt_iq(parts), 48_000, "mpt")]
    assert [row.get("status") for row in rows] == [17, 17, 18]
    assert [row.get("assembled_words") for row in rows] == [1, None, None]
    assert [[(p["role"], p["value"]) for p in row["parties"]] for row in rows] == [
        [("receiver", "3/21"), ("sender", "7/23")],
        [("receiver", "3/21")],
        [("receiver", "3/21"), ("sender", "3/29")],
    ]


def test_nxdn_dfa_cch_adjacent_and_multisegment_station_id():
    site = bytes.fromhex("180001020000000000000084000000000000")
    cch = bytes([0x1A, 0, 1, 2, 0x12, 0x34, 0x56, 0x78]) + bytes(10)
    adjacent = bytes([0x1B, 1, 2, 3, 0xAB, 0xCD, 4, 5, 6, 0x11, 0x22, 0, 0, 0, 0, 0, 0, 0])
    parts = [
        bytes([0x17, (2 << 6) | 5]) + b"DEMO-" + bytes(11),
        bytes([0x17, (0 << 6) | 1]) + b"X" + bytes(15),
        bytes([0x17, (1 << 6) | 2]) + b"-1" + bytes(14),
    ]
    iq = narrow_voice.cac([site, cch, adjacent, *parts], 2400)
    rows = [row for _, row in nxdn.frames(receive(iq))]
    by_type = {row["type"]: row for row in rows if row["type"] != "DST_ID_INFO"}
    assert by_type["CCH_INFO"]["addressing"] == "direct-frequency"
    assert by_type["CCH_INFO"]["channels"] == [0x1234, 0x5678]
    assert by_type["ADJ_SITE_INFO"]["addressing"] == "direct-frequency"
    assert [item["channel"] for item in by_type["ADJ_SITE_INFO"]["adjacent"]] == [0xABCD, 0x1122]
    stations = [row for row in rows if row["type"] == "DST_ID_INFO"]
    assert stations[-1]["station_id"] == "DEMO-X-1"


def _nxdn_short_packet(payload, *, cipher=0):
    crc = tx.crc(np.unpackbits(np.frombuffer(payload, np.uint8)), 0x04C11DB7, 32, 0xFFFFFFFF)
    body = payload + crc.to_bytes(4)
    size = 8
    chunks = [body[i : i + size].ljust(size, b"\0") for i in range(0, len(body), size)]
    padding = len(chunks) * size - len(body)
    header = bytes([0x38, 0, 32, 0, 21, 0, 23, cipher << 6, len(chunks) - 1, padding << 3]).ljust(
        size + 2, b"\0"
    )
    parts = [header]
    for index, chunk in enumerate(chunks):
        parts.append(bytes([0x39, 17 * (len(chunks) - 1 - index)]) + chunk)
    frames = [narrow_voice._frame(part, False, False) for part in parts]
    for frame in frames:
        frame[-144:] = 0
    return narrow_voice._iq(np.concatenate(frames), 2400)


def test_nxdn_short_text_latin1_gps_and_store(tmp_path):
    import json

    from airsweeper import listen_store

    record = b"A040506030231N1015.0000W02030.0000010090"
    for index, (payload, expected_text, gps) in enumerate(
        (
            (b"\x83\0line1\n\xe9", "line1\n\u00e9", None),
            (b"\x83\0" + record, record.decode(), (10.25, -20.5)),
        )
    ):
        rows: list[dict[str, Any]] = [
            {
                "utc": "2026-01-01T00:00:00.000000Z",
                "frequency_hz": 440_000_000,
                "mode": "nxdn-data",
                "sample_offset": round(delay * 2400),
                "decoder": "nxdn-data",
                "decoder_version": "7",
                "passed": True,
                "check": "LICH parity, block CRC and packet CRC32",
                "decoded": row,
            }
            for delay, row in nxdn.frames(receive(_nxdn_short_packet(payload)))
        ]
        packet: dict[str, Any] = rows[-1]["decoded"]
        assert packet["type"] == "data-packet"
        assert packet["text"] == expected_text and packet["frame_hex"] and packet["data_hex"]
        if gps:
            assert (packet["latitude"], packet["longitude"]) == gps
        with listen_store.run(tmp_path / f"nxdn-{index}.db", {}) as (db, run):
            listen_store.write(
                db, run, tmp_path, [("messages", row) for row in rows], {"path": "x"}
            )
            saved = [
                json.loads(item)["decoded"] for (item,) in db.execute("SELECT fields FROM messages")
            ]
        found = [row for row in saved if row.get("type") == "data-packet"]
        assert found and found[0]["text"] == expected_text
        assert found[0]["frame_hex"] and found[0]["data_hex"]
        if gps:
            assert (found[0]["latitude"], found[0]["longitude"]) == gps


def test_p25_vendor_mfid_and_protected_tdulc():
    def golay_unit(unit, payload, parity, symbol_bits):
        words = tx.reed_solomon(tx.sixes(tx.hex_bits(payload)), parity, 6, 0x43)
        if symbol_bits == 12:
            words = [high << 6 | low for high, low in zip(words[::2], words[1::2], strict=True)]
        data = [tx.bits_of(tx.golay24(word), symbol_bits + 12) for word in words]
        return tx.p25_unit(unit, np.concatenate(data))

    parts = [
        golay_unit(15, "cf0000000000000037", 12, 12),
        _tsbk("a8908100310041000017"),
        _tsbk("a8a48100310041000018"),
    ]
    rows = [row for _, row in p25.frames(receive(tx.p25_iq(np.concatenate(parts))))]
    termination = [row for row in rows if row.get("message") == "call-termination"]
    assert termination and termination[0]["source"] == 55
    vendor = [row for row in rows if row["type"] == "tsbk"]
    assert [(row["manufacturer"], row["opcode"], row.get("message")) for row in vendor] == [
        (0x90, 0x28, None),
        (0xA4, 0x28, None),
    ]
    assert all(row["frame_hex"] and "talkgroup" not in row for row in vendor)


def test_p25_vendor_dispatch_regroup_and_grant():
    from airsweeper.listen_trunk import _assignments

    regroup = p25._fields(bytes.fromhex("0090000a0014001e0028"))
    assert regroup["message"] == "group-regroup-add"
    assert regroup["supergroup"] == 10 and regroup["talkgroups"] == [20, 30, 40]
    assert regroup["groups"] == [10, 20, 30, 40]
    assert not {"channel", "talkgroup", "source", "grants"} & regroup.keys()
    assert list(_assignments("p25-data", regroup)) == []
    deleted = p25._fields(bytes.fromhex("0190000a0014001e0028"))
    assert deleted["message"] == "group-regroup-delete"
    assert list(_assignments("p25-data", deleted)) == []
    grant = p25._fields(bytes.fromhex("02904012340031000018"))
    assert grant["message"] == "group-regroup-channel-grant"
    assert (grant["channel"], grant["talkgroup"], grant["source"]) == (0x1234, 0x31, 0x18)
    assert grant["grants"] == [
        {
            "channel": 0x1234,
            "identifier": 1,
            "channel_number": 0x234,
            "talkgroup": 0x31,
            "source": 0x18,
        }
    ]
    assert list(_assignments("p25-data", grant)) == [(0x1234, None, 0x31, 0x18)]
    harris = p25._fields(bytes.fromhex("30a44700110022000033"))
    assert harris["message"] == "group-regroup-explicit-encryption"
    assert (harris["supergroup"], harris["key_id"], harris["target"]) == (0x11, 0x22, 0x33)
    assert not {"channel", "talkgroup", "source", "grants"} & harris.keys()
    assert list(_assignments("p25-data", harris)) == []
    standard = p25._fields(bytes.fromhex("00004012340031000018"))
    assert list(_assignments("p25-data", standard)) == [(0x1234, None, 0x31, 0x18)]


def test_trunk_assignments_keep_protected_and_vendor_grants():
    from airsweeper.listen_trunk import _assignments

    p25 = {
        "type": "tsbk",
        "manufacturer": 0x90,
        "opcode": 2,
        "service_options": 0x40,
        "channel": 3,
        "talkgroup": 31,
        "source": 24,
    }
    assert list(_assignments("p25-data", p25)) == [(3, None, 31, 24)]
    dmr = {
        "type": "CSBK",
        "feature_set": 0,
        "opcode": 49,
        "channel": 3,
        "grant_slot": 1,
        "destination": 31,
        "source": 24,
        "group": True,
        "protected": True,
    }
    assert list(_assignments("dmr-data", dmr)) == [(3, 1, 31, 24)]


def test_control_wires_edacs_extended_and_smartnet_channel_map(tmp_path):
    from airsweeper.listen import control

    first = (0x10 << 23) | (1 << 21) | 0x12345
    second = (7 << 20) | 0x23456
    bits = [tx.hex_bits("555557125555")]
    for word in (first, second):
        encoded = tx.bits_of(word << 12 | tx.cyclic(word, 28, 12, 0x1539), 40)
        bits.extend((encoded, 1 - encoded, encoded))
    iq = trunking.gfsk(np.tile(np.concatenate(bits), 7), 5, 48_000, 3000, 0.5)
    rows = decode_channel(_cut(tmp_path), 440_000_000, iq, "edacs", work=tmp_path).messages
    grants = [row["decoded"] for row in rows if row["decoded"].get("grant") == "voice-private"]
    assert grants and grants[0]["variant"] == "extended"
    assert (grants[0]["destination"], grants[0]["source"]) == (0x12345, 0x23456)

    idle = (0, 0, 0x2F8)
    grant = [(23, 0, 77), (0x0040, 1, 456)]
    words = [trunking.smartnet_word(*word) for word in [idle] * 4 + grant + [idle] * 4]
    iq = resample_poly(trunking.gfsk(np.concatenate(words), 10, 36_000, 2300, 0.5), 4, 3)
    batch = control.read(
        iq,
        _cut(tmp_path, "smart"),
        851_000_000,
        "smartnet",
        receive_channels=range(440, 500),
        transmit_channels=range(60, 90),
    )
    grants = [row["decoded"] for row in batch.messages if "grant" in row["decoded"]]
    assert grants and grants[0]["transmit_channel"] == 77
    assert (grants[0]["source"], grants[0]["talkgroup"], grants[0]["channel"]) == (23, 64, 456)


def _dpmr_slow_frames(frames, *, base=0):
    parts = []
    for fn, (mode, data) in enumerate(frames):
        info = np.r_[
            tx.bits_of(fn % 4, 2),
            tx.bits_of(base + 10 + fn % 4, 12),
            tx.bits_of(mode, 3),
            tx.bits_of(0, 6),
            tx.bits_of(data, 18),
        ]
        parts.extend(
            [
                tx.hex_bits("5ff77d" if fn % 2 == 0 else "577577"),
                _dpmr_copy(info, interleaved=True, poly=9, width=7),
                np.zeros(288, np.uint8),
            ]
        )
    return narrow_voice._iq(np.concatenate(parts), 2400)


def test_dpmr_slow_data_resets_at_call_identity_and_boundary():
    from airsweeper.listen.dpmr import _SlowData

    descriptor = (3 << 11) | (2 << 7) | (1 << 6) | 6
    first_call = _dpmr_slow_frames(
        [
            (2, descriptor),
            (2, descriptor),
            (1, (ord("A") << 9) | ord("B")),
            (1, 0),
        ]
    )
    second_call = _dpmr_slow_frames(
        [
            (1, (ord("C") << 9) | ord("D")),
            (1, 0),
        ],
        base=10,
    )
    for gap in (np.zeros(0, np.complex64), _dpmr_boundaries_iq()):
        rows = [
            row for _, row in dpmr.frames(receive(np.concatenate([first_call, gap, second_call])))
        ]
        texts = [row["text"] for row in rows if row.get("text")]
        assert texts == ["AB", "CD"]
        assert "ABCD" not in texts

    slow = _SlowData()
    assert not slow.feed({"communications_mode": 2, "slow_data": descriptor, "destination": 11})
    assert not slow.feed(
        {
            "communications_mode": 1,
            "slow_data": (ord("A") << 9) | ord("B"),
            "destination": 11,
        }
    )
    assert (
        slow.feed(
            {
                "communications_mode": 1,
                "slow_data": (ord("C") << 9) | ord("D"),
                "destination": 22,
            }
        )["text"]
        == "AB"
    )
    assert slow.flush()["text"] == "CD"


def test_dpmr_attached_text_carries_across_replay_window(tmp_path):
    payload = b"ABCDEFGHIJKLMNOPQRSTUVWXYZ012345"
    descriptor = (3 << 11) | (2 << 7) | (1 << 6) | len(payload)
    frames = [(2, descriptor), (2, descriptor)] + [
        (1, (payload[index] << 9) | payload[index + 1]) for index in range(0, len(payload), 2)
    ]
    burst = _dpmr_slow_frames(frames)
    iq = np.zeros(6 * 48_000, np.complex64)
    first = round(3.0 * 48_000)
    iq[first : first + burst.size] = burst

    single = [row["text"] for _, row in dpmr.frames(receive(iq)) if row.get("text")]
    assert single == [payload.decode()]
    batch = control.read(iq, _cut(tmp_path), 446_100_000, "dpmr-data")
    replay = [
        message["decoded"]["text"] for message in batch.messages if message["decoded"].get("text")
    ]
    assert replay == [payload.decode()]


def test_dpmr_flushed_text_keeps_previous_owner_across_windows(monkeypatch):
    from types import SimpleNamespace

    descriptor = (3 << 11) | (2 << 7) | (1 << 6) | 4
    bank: Any = SimpleNamespace(rate=48_000, symbols=lambda wave: None)
    slow = dpmr.new_state()

    def run(events, *, base_sample, owned, final):
        monkeypatch.setattr(dpmr, "_payload", lambda bank, symbols: iter(events))
        monkeypatch.setattr(dpmr, "_boundaries", lambda bank, symbols: iter(()))
        return list(
            dpmr.frames(
                bank,
                slow_state=slow,
                base_sample=base_sample,
                owned=owned,
                final=final,
            )
        )

    first = run(
        [
            (
                3.8,
                {
                    "type": "cch",
                    "communications_mode": 2,
                    "slow_data": descriptor,
                    "destination": 11,
                },
            ),
            (
                3.9,
                {
                    "type": "cch",
                    "communications_mode": 1,
                    "slow_data": (ord("A") << 9) | ord("B"),
                    "destination": 11,
                },
            ),
        ],
        base_sample=0,
        owned=range(4 * 48_000),
        final=False,
    )
    assert [row["destination"] for _, row in first] == [11, 11]
    assert "text" not in first[1][1]

    second = run(
        [
            (
                0.6,
                {
                    "type": "cch",
                    "communications_mode": 2,
                    "slow_data": descriptor,
                    "destination": 22,
                },
            ),
            (
                0.7,
                {
                    "type": "cch",
                    "communications_mode": 1,
                    "slow_data": (ord("C") << 9) | ord("D"),
                    "destination": 22,
                },
            ),
            (
                0.8,
                {
                    "type": "cch",
                    "communications_mode": 1,
                    "slow_data": (ord("E") << 9) | ord("F"),
                    "destination": 22,
                },
            ),
        ],
        base_sample=round(3.5 * 48_000),
        owned=range(4 * 48_000, 8 * 48_000),
        final=True,
    )
    assert first[1][1]["text"] == "AB"
    assert all(row["destination"] == 22 for _, row in second)
    assert [row.get("text") for _, row in second] == [None, None, "CDEF"]
    assert all(row.get("text") != "AB" for _, row in second)


def test_dpmr_cross_window_flushed_gps_publishes_position(tmp_path, monkeypatch):
    from types import SimpleNamespace

    record = b"A040506030231N1015.0000W02030.0000010090"
    descriptor = (3 << 11) | (2 << 7) | (1 << 6) | 63
    bank: Any = SimpleNamespace(rate=48_000, symbols=lambda wave: None)
    monkeypatch.setattr(control, "receive", lambda part: bank)
    calls = 0

    def payload(bank, symbols):
        nonlocal calls
        calls += 1
        if calls != 1:
            return iter(())
        events = [
            (
                3.8,
                {
                    "type": "cch",
                    "communications_mode": 2,
                    "slow_data": descriptor,
                    "destination": 11,
                },
            )
        ]
        for index in range(20):
            pair = record[index * 2 : index * 2 + 2]
            events.append(
                (
                    3.81 + index * 0.005,
                    {
                        "type": "cch",
                        "communications_mode": 1,
                        "slow_data": (pair[0] << 9) | pair[1],
                        "destination": 11,
                    },
                )
            )
        return iter(events)

    def boundaries(bank, symbols):
        if calls != 2:
            return iter(())
        return iter(
            [
                (
                    0.6,
                    {
                        "type": "end",
                        "frame_hex": "00",
                        "ack_requested": False,
                        "wait_code": 0,
                    },
                )
            ]
        )

    monkeypatch.setattr(dpmr, "_payload", payload)
    monkeypatch.setattr(dpmr, "_boundaries", boundaries)
    batch = control.read(
        np.zeros(5 * 48_000, np.complex64), _cut(tmp_path), 446_100_000, "dpmr-data"
    )
    fixes = [
        message
        for message in batch.messages
        if (message["decoded"].get("latitude"), message["decoded"].get("longitude"))
        == (10.25, -20.5)
    ]
    assert len(fixes) == 1
    assert len(batch.positions) == 1
    position = batch.positions[0]
    assert (position["format"], position["check"], position["passed"]) == (
        "dpmr",
        "paired CCH Hamming and CRC7",
        True,
    )
    assert (position["latitude"], position["longitude"]) == (10.25, -20.5)
    assert position["sample_offset"] == fixes[0]["sample_offset"]


def test_dpmr_slow_data_text_status_and_gps(tmp_path):
    import json

    from airsweeper import listen_store

    descriptor = (3 << 11) | (2 << 7) | (1 << 6) | 4
    iq = _dpmr_slow_frames(
        [
            (2, descriptor),
            (2, descriptor),
            (1, (ord("D") << 9) | ord("E")),
            (1, (ord("M") << 9) | ord("O")),
        ]
    )
    rows = [row for _, row in dpmr.frames(receive(iq))]
    decoded = [row for row in rows if row.get("text") == "DEMO"]
    assert decoded and decoded[0]["frame_hex"] and decoded[0]["encoding"] == "ascii"
    stored = [
        {
            "utc": "2026-01-01T00:00:00.000000Z",
            "frequency_hz": 446_100_000,
            "mode": "dpmr-data",
            "sample_offset": index,
            "decoder": "dpmr-data",
            "decoder_version": "2",
            "passed": True,
            "check": "paired CCH Hamming and CRC7",
            "decoded": row,
        }
        for index, row in enumerate(rows)
    ]
    with listen_store.run(tmp_path / "dpmr.db", {}) as (db, run):
        listen_store.write(db, run, tmp_path, [("messages", row) for row in stored], {"path": "x"})
        saved = [
            json.loads(item)["decoded"] for (item,) in db.execute("SELECT fields FROM messages")
        ]
    assert any(row.get("text") == "DEMO" and row.get("frame_hex") for row in saved)

    status_desc = (3 << 11) | (1 << 7) | (1 << 6) | 1
    rows = [
        row
        for _, row in dpmr.frames(
            receive(
                _dpmr_slow_frames([(2, status_desc), (2, status_desc), (1, 7 << 9), (1, 7 << 9)])
            )
        )
    ]
    assert any(row.get("status") == 7 for row in rows)

    record = b"A040506030231N1015.0000W02030.0000010090"
    gps_desc = (3 << 11) | (2 << 7) | (1 << 6) | 40
    frames = [(2, gps_desc), (2, gps_desc)]
    for index in range(0, 40, 2):
        pair = record[index : index + 2]
        frames.append((1, (pair[0] << 9) | pair[1]))
    rows = [row for _, row in dpmr.frames(receive(_dpmr_slow_frames(frames)))]
    fixes = [row for row in rows if "latitude" in row]
    assert fixes and (fixes[0]["latitude"], fixes[0]["longitude"]) == (10.25, -20.5)
    assert fixes[0]["speed_kmh"] == 18.52 and fixes[0]["measurements"]
