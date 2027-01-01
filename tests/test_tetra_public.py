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
    for row in [*calls.values(), *text]:
        assert not row.keys() & {
            "call_id",
            "source",
            "destination",
            "data_hex",
            "frame_hex",
            "message_reference",
            "timestamp",
        }
        assert {p["role"] for p in row["parties"]} == {"network"}


def test_tetra_public_rejects_private_unsupported_and_malformed_frames():
    call = f"{17:014b}"
    release = "01000110" + call + "001010"
    private_alert = "01000000" + call + "0011000"
    private_connect = "01000010" + call + "00010000000"
    private_disconnect = "01000100" + call + "001010"
    # MM D-LOCATION UPDATE ACCEPT (16.11/16.75), ITSI attach subtype, no options.
    # Registration replies are private even with the SSI information element absent.
    registration = "00101010110"
    malformed = _resource(release)
    malformed[76] = 1  # A second one after the real marker is not fill.
    frames = [
        _resource(release, encrypted=True),
        _resource(release, address=42),
        _resource(release[:-1] + "1" + "1001010"),  # optional elements present
        _resource(private_alert, address=42),
        _resource(private_connect, address=42),
        _resource(private_disconnect, address=42),
        _resource(registration, address=42),
        _resource(registration),
        malformed,
        _resource(_sds(b"\x02\x00\xc1", sender=42)),
        _resource(_sds(b"\x82\x00\x35\x01OK"), address=42),
        _resource(_sds(b"\x82\x10\x35\x01OK")),  # report, not transfer
        _resource(_sds(b"\x82\x01\x35\x01OK")),  # store and forward
        _resource(_sds(b"\x82\x04\x35\x01OK")),  # asks for delivery report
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
