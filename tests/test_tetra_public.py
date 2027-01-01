"""Invented public TETRA signalling through the saved-channel reader."""

import numpy as np
from scipy.signal import resample_poly

from airsweeper.listen import decode_channel
from airsweeper.listen.bank import TETRA_PASSBAND_HZ, channels
from airsweeper.listen.recordings import Cut, utc
from airsweeper.listen.tetra import blocks
from airsweeper.sigmf import FULL_SCALE, read_meta
from airsweeper.synth import tetra
from airsweeper.synth.scene import write_scene

_ALL_STATIONS = (1 << 24) - 1


def _resource(pdu, *, address=_ALL_STATIONS, encrypted=False):
    # EN 300 392-2 V3.8.1 table 21.55: clear SSI, explicit length, no MAC options.
    # The explicit length includes the fill marker and its zeros (clause 23.4.3).
    body = "001" + format(address, "024b") + "0000010" + pdu
    fill = -(13 + len(body)) % 8
    size = (13 + len(body) + fill) // 8
    prefix = f"00{int(bool(fill))}0{int(encrypted):02b}0{size:06b}"
    end = "1" + "0" * (fill - 1) if fill else ""
    return np.array(list(map(int, (prefix + body + end).ljust(268, "0"))), dtype=np.uint8)


def _sds(data, *, sender=_ALL_STATIONS, bits=None, optional=0):
    payload = "".join(f"{value:08b}" for value in data)
    size = len(payload) if bits is None else bits
    # BL-UDATA carries MM/CMCE/MLE discriminator; this is CMCE D-SDS-DATA,
    # SSI sender and user-defined type 4 (table 14.13, clause 14.8.52).
    return "0100111101" + format(sender, "024b") + f"11{size:011b}{payload[:size]}{optional}"


def _downlink(*frames):
    return resample_poly(tetra.make_down(np.random.default_rng(8), 2, sequence=frames), 2, 3)


def _saved_reader(tmp_path, iq):
    centre, rate = 440_000_000, 48_000
    write_scene(tmp_path, "invented", iq, centre, rate)
    meta = read_meta(tmp_path / "invented.sigmf-meta")
    cut = Cut(
        tmp_path / meta.file,
        utc(meta.start),
        meta.rate_hz,
        meta.centre_hz,
        meta.usable_hz or meta.rate_hz,
        meta.format,
        meta.scale * (meta.full_scale or FULL_SCALE[meta.format]),
        0,
        meta.samples,
        meta.frames,
    )
    work = tmp_path / "work"
    work.mkdir(mode=0o700)
    samples = np.concatenate(
        list(channels(cut, [centre], 1, passband_hz=TETRA_PASSBAND_HZ)), axis=1
    )[0]
    batch = decode_channel(cut, centre, samples, mode="tetra-bsch", work=work, database=False)
    assert not batch.positions
    assert all(row["passed"] and row["frequency_hz"] == centre for row in batch.messages)
    return [row["decoded"] for row in batch.messages]


def test_tetra_public_saved_signalling_and_text(tmp_path):
    # Tables 14.11, 14.12, 14.16 and 14.66. The all-stations group sees a call
    # timer reset, end of transmission and release. Do not publish the call ID.
    call = f"{17:014b}"
    controls = ("01000101" + call + "100", "01001001" + call + "10", "01000110" + call + "001010")
    # D-NWRK-BROADCAST advertises registration for a CA neighbour (tables
    # 18.3, 18.22, 18.26 and 18.64). The services element alone carries bit 11.
    ca = "00101" + "10" + "1" + "01" + f"{73:012b}" + "1" + "00000001" + "100001100000" + "00"
    ca_broadcast = "101010" + "0" * 18 + "101001" + ca
    # D-NWRK-BROADCAST-DA advertises forward registration in the top of an
    # eight-bit field (tables 18.4, 18.23 and 18.65).
    da = "00001111" + "10000000" + "10000" + f"{255:012b}" + "0010100"
    da_broadcast = "10111100000001" + "0000001001" + da + "000000"
    # Table 29.33 packs septets 41, 1b, 14, 01 (A, escape, ^, £), low bits first
    # within successive octets. Both the TL and simple protocols use table 29.29.
    simple_gsm = b"\x02\x00\xc1\x0d\x25\x00"
    utf16 = b"\x09\x1a" + "Ω雪🙂".encode("utf-16-be")
    tl = b"\x82\x02\xa5\x01" + b"Caf\xe9"
    # TL transfer with timestamp: UTC, month/day 1, hour/minute 0.
    tl_timed = b"\x82\x00\x35\x9a\x41\x08\x00" + "雪".encode("utf-16-be")
    frames = [*controls, ca_broadcast, da_broadcast, *map(_sds, (simple_gsm, utf16, tl, tl_timed))]
    fields = _saved_reader(tmp_path, _downlink(*map(_resource, frames)))
    assert any(row["type"] == "sync" for row in fields)
    calls = {row["type"]: row for row in fields if row["type"].startswith("d-")}
    assert calls.keys() == {"d-info", "d-tx-ceased", "d-release"}, (
        "missing public CMCE call control"
    )
    assert calls["d-info"]["reset_call_timeout"] is True
    assert calls["d-tx-ceased"]["request_permission"] == 1
    assert calls["d-release"]["disconnect_cause"] == 5
    neighbours = next(f["neighbours"] for f in fields if f["type"] == "network-broadcast")
    assert [(n["carrier"], n["forward_registration"], n["registration"]) for n in neighbours] == [
        (73, True, True)
    ]
    neighbours_da = next(f["neighbours_da"] for f in fields if f["type"] == "network-da")
    assert [(n["carrier"], n["forward_registration"]) for n in neighbours_da] == [(255, True)]
    text = [row for row in fields if row["type"] == "broadcast-sds"]
    assert {(row.get("text"), row["protocol_id"], row.get("text_coding")) for row in text} == {
        ("A^£", 2, 0),
        ("Ω雪🙂", 9, 26),
        ("Café", 130, 1),
        ("雪", 130, 26),
    }
    for row in calls.values():
        assert row["call_id"] == 17
        assert row["frame_hex"] and row["certainty"] == "decoded"
        assert row.keys().isdisjoint({"source", "destination", "data_hex"})
        assert {p["role"] for p in row["parties"]} == {"network"}
    sender = {"scheme": "tetra-ssi", "role": "sender", "value": str(_ALL_STATIONS)}
    for row in text:
        assert row["source"] == _ALL_STATIONS
        assert row["data_hex"] and row["frame_hex"]
        assert row["certainty"] == "decoded"
        assert sender in row["parties"]
        assert {p["role"] for p in row["parties"]} == {"network", "sender"}
    tl_rows = {row["message_reference"]: row for row in text if row["protocol_id"] == 130}
    assert set(tl_rows) == {0xA5, 0x35}
    assert tl_rows[0xA5]["short_form_report"] is False
    assert tl_rows[0x35]["short_form_report"] is True
    assert tl_rows[0x35]["timestamp"] == 0x410800
    assert "timestamp" not in tl_rows[0xA5]


def test_tetra_public_rejects_private_unsupported_and_malformed_frames():
    call = f"{17:014b}"
    release = "01000110" + call + "001010"
    malformed = _resource(release)
    malformed[76] = 1  # A second one after the real marker is not fill.
    # An encrypted MAC-RESOURCE keeps its clear header and withholds only the ciphertext.
    encrypted = [
        row
        for _, row in blocks(_downlink(_resource(release, encrypted=True)))
        if row["type"] != "sync"
    ]
    assert encrypted and all(row["type"] == "mac-resource" for row in encrypted)
    assert all(row["broadcast_address"] == _ALL_STATIONS for row in encrypted)
    assert all(row["encrypted"] is True and row["payload_skipped"] is True for row in encrypted)
    assert all("frame_hex" not in row and "data_hex" not in row for row in encrypted)
    # ITSI attach has no SSI option here and the resource has no individual recipient.
    registration = "00101010110"
    frames = [
        _resource(release[:-1] + "1" + "1001010"),  # optional elements on all-stations summary
        _resource(registration),  # all-stations MM is not addressed registration
        malformed,
        _resource(_sds(b"\x02\x00\xc1", sender=42)),  # invalid GSM padding
        _resource(_sds(b"\x82\x10\x35\x01OK")),  # report, not transfer
        _resource(_sds(b"\x82\x01\x35\x01OK")),  # truncated store and forward control
        _resource(_sds(b"\x82\x00\x35\x81OK")),  # timestamp takes three octets
        _resource(_sds(b"\x82\x00\x35\x81\x41\x08\x3cOK")),  # invalid minute
        _resource(_sds(b"\x09\x1aA")),  # odd UTF-16BE length
        _resource(_sds(b"\x09\x1a\xd8\x00")),  # unpaired surrogate
        _resource(_sds(b"\x02\x00\x1b")),  # dangling GSM extension escape
        _resource(_sds(b"\x02\x00\xc1")),  # non-zero bits above the sole septet
        _resource(_sds(b"\x02\x00A", bits=23)),
        _resource(_sds(b"\x02\x7fOK")),  # unsupported coding extension
    ]
    # Exercise each rejection with a valid SCH checksum and a real BSCH anchor.
    fields = [row for _, row in blocks(_downlink(*frames))]
    assert any(row["type"] == "sync" for row in fields)
    assert {row["type"] for row in fields} == {"sync"}


def test_tetra_public_rejects_bad_sch_checks_and_noise(monkeypatch):
    crc = tetra.crc

    def damaged_sch(data, *args):
        # Keep the synchronisation block valid and encode a wrong SCH check.
        return crc(data, *args) ^ (1 if len(data) == 268 else 0)

    monkeypatch.setattr(tetra, "crc", damaged_sch)
    frame = _resource(_sds(b"\x82\x00\x35\x01OK"))
    iq = _downlink(frame)
    assert {f["type"] for _, f in blocks(iq)} == {"sync"}
    noise = np.random.default_rng(5).standard_normal((iq.size, 2), dtype=np.float32)
    assert not list(blocks(noise.view(np.complex64)[:, 0]))


def test_tetra_clear_mm_attach_and_cmce_point_to_point(tmp_path):
    # Clear addressed MM registration and CMCE call-control PDUs per
    # ETSI EN 300 392-2 clauses 16.9.2 and 14.7.1.
    call = f"{29:014b}"
    # MM (discriminator 001):
    # - D-LOCATION UPDATE ACCEPT (0101), accept_type=3 (itsi-attach), o_bit=1,
    #   ssi present (1 + 24b=1001), ext absent (0), sub_class absent (0),
    #   energy absent (0), SCCH absent (0). Type 3 element 5 wraps a Type 4
    #   Group Identity Downlink (Annex E.11), rather than putting it at top level.
    gid_body = "000001" + "0" + "11" + "100" + "00" + f"{5001:024b}"
    gid_element = "1" + "0111" + f"{len(gid_body):011b}" + gid_body + "0"
    group_accept = "001" + gid_element  # accept, reserved, O-bit, nested element
    loc_accept = (
        "001010101111"
        + f"{1001:024b}"
        + "0000"
        + "10101"
        + f"{len(group_accept):011b}"
        + group_accept
        + "0"
    )
    # - D-LOCATION UPDATE REJECT (0111), type=3, cause=5, cipher_control=0, o_bit=0.
    loc_reject = "001" + "0111" + "011" + "00101" + "0" + "0"
    # - D-LOCATION UPDATE PROCEEDING (1001), ssi=1002, ext=(999<<14)|123, o_bit=0.
    loc_proc = "001" + "1001" + f"{1002:024b}" + f"{(999 << 14) | 123:024b}" + "0"
    # - D-ATTACH/DETACH GROUP IDENTITY ACK (1011), accept=0, res=0, o_bit=1,
    #   m_bit=1, elem_id=7 (GroupIdentityDownlink), len=38 bits:
    #   count=1 (6b), attach=0 (1b), lifetime=3 (2b), class=4 (3b), addr_type=0 (2b), gssi=5001 (24b),
    #   closing m_bit=0.
    grp_ack = "0011011001" + gid_element

    # CMCE (discriminator 010) addressed to SSI 42:
    # - D-ALERT (00000): call_id, setup_timeout=3, res=1, duplex=1, queued=0, o_bit=0
    d_alert = "010" + "00000" + call + "011" + "1" + "1" + "0" + "0"
    # - D-CALL-PROCEEDING (00001): call_id, setup_timeout=2, hook=1, duplex=0, o_bit=0
    d_proc = "010" + "00001" + call + "010" + "1" + "0" + "0"
    # - D-CONNECT (00010) with priority 3, clear Basic Service, no other options.
    d_connect = "01000010" + call + "01001001011" + "10011" + "100000000" + "000"
    # - D-CONNECT-ACK (00011): call_id, timeout=4, tx_grant=0, req_perm=1, o_bit=0
    d_conn_ack = "010" + "00011" + call + "0100" + "00" + "1" + "0"
    # - D-DISCONNECT (00100): call_id, cause=7, o_bit=0
    d_disc = "010" + "00100" + call + "00111" + "0"
    # - D-INFO (00101): call_id, reset=1, poll=0, o_bit=0 (addressed to SSI 42)
    d_info = "010" + "00101" + call + "1" + "0" + "0"
    # - D-RELEASE (00110): call_id, cause=1, o_bit=0 (addressed to SSI 42)
    d_rel = "010" + "00110" + call + "00001" + "0"
    # - D-TX-CEASED (01001): call_id, req_perm=0, o_bit=0 (addressed to SSI 42)
    d_ceased = "010" + "01001" + call + "0" + "0"
    # - D-TX-CONTINUE (01010): call_id, do_continue=1, req_perm=0, o_bit=0
    d_cont = "010" + "01010" + call + "1" + "0" + "0"
    # - D-TX-WAIT (01100): call_id, req_perm=1, o_bit=0
    d_wait = "010" + "01100" + call + "1" + "0"
    # - D-TX-INTERRUPT (01101): call_id, tx_grant=2, req_perm=1, enc=0, res=0, o_bit=0
    d_intr = "010" + "01101" + call + "10" + "1" + "0" + "0" + "0"

    frames = [
        _resource(pdu, address=42)
        for pdu in (
            loc_accept,
            loc_reject,
            loc_proc,
            grp_ack,
            d_alert,
            d_proc,
            d_connect,
            d_conn_ack,
            d_disc,
            d_info,
            d_rel,
            d_ceased,
            d_cont,
            d_wait,
            d_intr,
        )
    ]
    rows = {row["type"]: row for row in _saved_reader(tmp_path, _downlink(*frames))}
    attach = rows["d-location-update-accept"]
    assert attach["accept_type"] == "itsi-attach"
    assert attach["ssi"] == 1001
    assert attach["groups"][0]["gssi"] == 5001
    assert {"scheme": "tetra-ssi", "role": "receiver", "value": "1001"} in attach["parties"]
    assert attach["certainty"] == "decoded" and attach["frame_hex"] and "content" not in attach
    assert rows["d-location-update-reject"]["reject_cause"] == 5
    assert (
        rows["d-location-update-proceeding"]["ssi"],
        rows["d-location-update-proceeding"]["mcc"],
    ) == (1002, 999)
    assert rows["d-attach-detach-group-identity-ack"]["groups"] == [
        {"action": "attach", "lifetime": 3, "class_of_usage": 4, "gssi": 5001}
    ]
    assert {"scheme": "tetra-group", "role": "group", "value": "5001"} in rows[
        "d-attach-detach-group-identity-ack"
    ]["parties"]
    for name in (
        "d-alert",
        "d-call-proceeding",
        "d-connect",
        "d-connect-ack",
        "d-disconnect",
        "d-info",
        "d-release",
        "d-tx-ceased",
        "d-tx-continue",
        "d-tx-wait",
        "d-tx-interrupt",
    ):
        assert rows[name]["call_id"] == 29 and rows[name]["destination"] == 42
    assert rows["d-disconnect"]["disconnect_cause"] == 7
    assert (
        rows["d-connect"]["transmission_grant"] == 1 and rows["d-connect"]["call_ownership"] is True
    )
    assert rows["d-connect"]["priority"] == 3 and rows["d-connect"]["basic_service"] == 0
    assert rows["d-tx-continue"]["do_continue"] is True
    assert rows["d-tx-interrupt"]["transmission_grant"] == 2


def test_tetra_addressed_signalling_without_options(tmp_path):
    # These exact PDUs were previously rejected even on clear addressed resources.
    call = f"{17:014b}"
    cases = (
        ("00101010110", "d-location-update-accept", {"accept_type": "itsi-attach"}),
        ("01000000" + call + "0011000", "d-alert", {"call_timeout_setup": 1, "duplex": 0}),
        (
            "01000010" + call + "00010000000",
            "d-connect",
            {"call_timeout": 1, "transmission_grant": 0},
        ),
        ("01000100" + call + "001010", "d-disconnect", {"disconnect_cause": 5}),
        ("01000110" + call + "001010", "d-release", {"disconnect_cause": 5}),
    )
    clear_frames = [_resource(pdu, address=42) for pdu, _, _ in cases]
    rows = [
        row for row in _saved_reader(tmp_path, _downlink(*clear_frames)) if row["type"] != "sync"
    ]
    expected_by_type = {name: expected for _, name, expected in cases}
    assert {row["type"] for row in rows} == expected_by_type.keys()
    for row in rows:
        name = row["type"]
        expected = expected_by_type[name]
        assert {key: row[key] for key in expected} == expected
        assert row["destination"] == 42 and row["optional_elements"] is False
        assert {"scheme": "tetra-ssi", "role": "receiver", "value": "42"} in row["parties"]
        assert row["encryption_mode"] == 0
        assert row["certainty"] == "decoded"
        assert row["frame_hex"] and row.keys().isdisjoint({"content", "text"})
        if name == "d-location-update-accept":
            assert "ssi" not in row
        else:
            assert row["call_id"] == 17

    marked_frames = [_resource(pdu, address=42, encrypted=True) for pdu, _, _ in cases]
    marked = [row for _, row in blocks(_downlink(*marked_frames)) if row["type"] != "sync"]
    assert marked and all(row["type"] == "mac-resource" for row in marked)
    assert all(row["destination"] == 42 and row["encryption_mode"] == 1 for row in marked)
    assert all(row["encrypted"] is True and row["payload_skipped"] is True for row in marked)
    assert all("frame_hex" not in row and "data_hex" not in row for row in marked)
    assert all(
        {"scheme": "tetra-ssi", "role": "receiver", "value": "42"} in row["parties"]
        for row in marked
    )


def test_tetra_clear_headers_beside_encryption_bits_and_reject_near_miss():
    call = f"{29:014b}"
    # Security MM PDUs (D-OTAR=0, D-AUTHENTICATION=1), ciphered MM reject,
    # encrypted CMCE D-TX-INTERRUPT (enc=1), encrypted D-CONNECT basic service,
    # and MAC-encrypted D-LOCATION UPDATE ACCEPT all retain their clear headers.
    d_otar = "001" + "0000" + "00000000"
    d_auth = "001" + "0001" + "00000000"
    ciphered_reject = "001" + "0111" + "011" + "00101" + "1" + "0000000000" + "0"
    enc_interrupt = "010" + "01101" + call + "10" + "1" + "1" + "0" + "0"
    # D-CONNECT with o_bit=1, priority absent (0), basic_service present (1) with enc bit 4 set (0x10).
    enc_connect = (
        "010"
        + "00010"
        + call
        + "0100"
        + "1"
        + "0"
        + "01"
        + "0"
        + "1"
        + "1"
        + "0"
        + "1"
        + "00010000"
        + "000"
    )
    loc_accept = "001" + "0101" + "011" + "0"
    security_option = "0010101011100000" + "10011" + "00000000001" + "0" + "0"
    truncated_connect = "01000010" + call + "01001001011" + "01" + "0000"
    # A D-RELEASE with O=0 cannot have extra data before the fill marker.
    extra_release = "01000110" + call + "000010" + "01010101"
    accepted = [
        _resource(ciphered_reject, address=42),
        _resource(enc_interrupt, address=42),
        _resource(enc_connect, address=42),
        _resource(loc_accept, address=42, encrypted=True),
    ]
    rows = {}
    for _, row in blocks(_downlink(*accepted)):
        if row["type"] != "sync":
            rows.setdefault(row["type"], row)
    assert set(rows) == {"d-location-update-reject", "d-tx-interrupt", "d-connect", "mac-resource"}
    reject = rows["d-location-update-reject"]
    assert reject["cipher_control"] is True and reject["ciphering_parameters"] == 0
    assert reject["reject_cause"] == 5 and reject["certainty"] == "decoded"
    assert reject["frame_hex"]
    interrupt = rows["d-tx-interrupt"]
    assert interrupt["encryption_control"] is True and interrupt["reserved"] is False
    assert interrupt["call_id"] == 29 and interrupt["certainty"] == "decoded"
    assert interrupt["frame_hex"]
    connect = rows["d-connect"]
    assert connect["basic_service"] == 16 and connect["call_id"] == 29
    assert connect["certainty"] == "decoded" and connect["frame_hex"]
    mac = rows["mac-resource"]
    assert mac["encrypted"] is True and mac["payload_skipped"] is True
    assert mac["destination"] == 42 and "frame_hex" not in mac and "data_hex" not in mac
    rejected = [
        _resource(d_otar, address=42),
        _resource(d_auth, address=42),
        _resource(security_option, address=42),
        _resource(truncated_connect, address=42),
        _resource(extra_release, address=42),
    ]
    assert {row["type"] for _, row in blocks(_downlink(*rejected))} == {"sync"}
