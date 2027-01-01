"""Checked clear signalling on invented channels, without hardware or a store."""

import numpy as np
from scipy.signal import resample_poly

from airsweeper import listen_fields
from airsweeper.listen import dpmr, edacs, nxdn, p25, smartnet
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
    assert len(rows) == 7
    aff, reg, tdma, vu, sccb, service, vendor = rows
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
    assert len(rows) == 2, "missing checked clear P25 link control"
    group, unit = rows
    assert (group["variant"], group["source"], group["talkgroup"]) == ("ldu1", 21, 49)
    assert (unit["source"], unit["destination"]) == (25, 53)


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
    assert rows[-1]["channel"] == 0x123
    srv = next(row for row in rows if row["type"] == "SRV_INFO")
    assert (srv["location_id"], srv["service_information"], srv["restriction_information"]) == (
        258,
        896,
        0x04700B,
    )
    assert next(row for row in rows if row["type"] == "DST_ID_INFO")["station_id"] == "DEMO-X"
    assert not read(narrow_voice.cac(words, 2400, damage=True))
    assert not read(np.random.default_rng(31).permutation(iq))


def test_smartnet_checked_pairs_and_parties():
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
    iq = resample_poly(trunking.gfsk(np.concatenate(encoded), 10, 36000, 2300, 0.5), 4, 3)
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


def test_dpmr_duplicate_header_and_end_status():
    # ETSI TS 102 658 table 5.4 and clauses 11.5 and 11.6.
    header = tx.hex_bits("000002100003132000")
    ending = tx.bits_of((1 << 15) | (1 << 13) | (2 << 9) | (17 << 4), 17)

    def signal(*, damage=False):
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

    iq = signal()
    rows = [row for _, row in dpmr.frames(receive(iq))]
    assert [row["type"] for row in rows] == ["header", "end"], "missing checked dPMR header or end"
    assert (rows[0]["source"], rows[0]["destination"], rows[0]["communications_mode"]) == (
        49,
        33,
        1,
    )
    assert (rows[1]["status"], rows[1]["ack_requested"], rows[1]["wait_code"]) == (17, True, 2)
    assert not list(dpmr.frames(receive(signal(damage=True))))
    assert not list(dpmr.frames(receive(np.random.default_rng(36).permutation(iq))))


def test_mpt_head_complete_ascii_only():
    # MPT 1327 HEAD+2 followed by MPT 1343 ASCII: 41 character bits in
    # the first word, then 46, so the sixth character straddles the boundary.
    def checked(info):
        return info << 16 | trunking.mpt_checks(info)

    head = checked(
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
    lead = checked((1 << 46) | (3 << 43) | (1 << 42) | (payload >> 46))
    body = checked(payload & ((1 << 46) - 1))
    control = trunking.mpt_system_word(41)

    def iq(words):
        bits = np.concatenate([tx.bits_of(word, 64) for word in words])
        tones = np.repeat(np.where(bits, 1200.0, 1800.0), 40)
        return tx.fm(1500 * np.sin(2 * np.pi * np.cumsum(tones) / 48_000), 48_000)

    capture = iq([control, head, lead, body, control, head, lead, body ^ 1, control, head, lead])
    rows = [row for _, _, row in listen_fields.narrow(capture, 48_000, "mpt")]
    decoded = [row for row in rows if row.get("content") == text]
    assert len(decoded) == 1, "missing complete checked MPT short data text"
    assert decoded[0]["control_system"] == 41 and decoded[0]["message"] == "HEAD"
    assert decoded[0]["assembled_words"] == 2
    assert sum(row.get("message") == "HEAD" for row in rows) == 3
    shuffled = np.random.default_rng(37).permutation(capture)
    assert not list(listen_fields.narrow(shuffled, 48_000, "mpt"))
