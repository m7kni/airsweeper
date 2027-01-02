"""Invented aviation bursts through the harvest packet and CLI boundaries."""

import json
import sqlite3
from contextlib import closing

import numpy as np
import pytest

from airsweeper import cli
from airsweeper.channel import Channel
from airsweeper.harvest import events
from airsweeper.model import Candidate, Span
from airsweeper.sigmf import Meta
from airsweeper.synth import acars, vdlreader
from airsweeper.synth.aviation import _odd_parity, _reflected_crc
from airsweeper.synth.offline_decoders import arinc622
from airsweeper.synth.scene import write_scene
from tests.test_listen import _tool

# Ground station address (type 4) and invented aircraft address 00012D (type 1).
_DOWN = bytes.fromhex("04007084 100040b5")
_UP = bytes.fromhex("100040b4 04007085")


def _embedded(text, *, label="H1", damage=None):
    body = _odd_parity(f"2.TEST1A\x15{label}1\x02M01AZZ0001{text}\x03".encode())
    check = _reflected_crc(body, 0, invert=False)
    if damage == "bcs":
        check = bytes([check[0] ^ 1, check[1]])
    return _DOWN + b"\x00\xff\xff\x01" + body + check + (b"" if damage == "del" else b"\x7f")


def _harvest(iq, mode, *, retain=True):
    rate = 48000 if mode == "acars" else vdlreader.RATE
    hz = 131_000_000 if mode == "acars" else 136_000_000
    spans = (Span(0, len(iq) / rate),)
    candidate = Candidate(-1, hz - 12000, hz + 12000, hz, 0, 0, 0, spans)
    meta = Meta("test", "cf32_le", rate, hz, len(iq), "2026-01-01T00:00:00Z", "test")
    return events.packets(meta, Channel(candidate, rate, iq, spans, 1), f"packet-{mode}", retain)


def test_embedded_acars(monkeypatch, tmp_path):
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setenv("AIRSWEEPER_DECODER_DIR", str(tmp_path))
    text = acars.position()
    iq = vdlreader.burst(
        _embedded(text), _embedded(text, damage="bcs"), _embedded(text, damage="del")
    )
    (report, broken, partial, unterminated), counts = _harvest(iq, "vdl2")
    fields = report[1]["decoded"]
    assert fields["label"] == "H1"
    assert (fields["registration"], fields["flight_id"], fields["text"]) == (
        "TEST1A",
        "ZZ0001",
        text,
    )
    assert fields["parties"] == [
        {"role": "sender", "scheme": "icao24", "value": "00012D"},
        {"role": "receiver", "scheme": "avlc", "value": "04007084"},
        {"role": "sender", "scheme": "registration", "value": "TEST1A"},
        {"role": "sender", "scheme": "flight", "value": "ZZ0001"},
    ]
    assert report[0] == "positions" and report[1]["mode"] == "vdl2"
    assert (report[1]["latitude"], report[1]["longitude"]) == (-0.5, -0.25)
    for kind, row in (broken, unterminated):
        assert kind == "messages" and row["decoded"]["type"] == "ACARS"
        assert not {"text", "frame_hex"} & row["decoded"].keys()
    kind, marked = partial
    assert kind == "messages" and marked["passed"] is False and marked.get("check") is None
    assert marked["partial_decode"]["reason"] == "check_failed"
    assert marked["decoded"] == {"label": "H1", "direction": "downlink"}
    assert marked["sample_offset"] == broken[1]["sample_offset"]
    assert counts == (3, 0)  # Only the link FCS is counted, not the inner ACARS checks.
    summary, other_counts = _harvest(iq, "vdl2", retain=False)
    assert other_counts == counts and not any("partial_decode" in row for _, row in summary)


def test_xid_station_fields():
    # VDL-specific group: autotune, one frequency-support entry, coverage, two
    # nearest airports and a pair of signed 12-bit coordinates in tenths.
    params = bytes.fromhex("4002 2ce4 c006 2d0204007084 c104") + b"XXXX"
    params += b"\xc3\x08ZZZZQQQQ" + bytes.fromhex("c803 ffb003")
    xid = _UP + b"\xbf\x82\xf0" + len(params).to_bytes(2, "big") + params
    ((kind, row),), _ = _harvest(vdlreader.burst(xid), "vdl2")
    fields = row["decoded"]
    assert fields["airport_coverage"] == ["XXXX"]
    assert fields["nearest_airports"] == ["ZZZZ", "QQQQ"]
    assert fields["autotune_frequency_hz"] == 133_000_000
    assert fields["alternate_frequencies_hz"] == [133_300_000]
    assert fields["parties"][1] == {"role": "receiver", "scheme": "icao24", "value": "00012D"}
    assert kind == "positions" and (row["latitude"], row["longitude"]) == (-0.5, 0.3)


def test_atn_header_without_payload():
    # ISO 8473 full header, two one-byte synthetic NSAPs, checksum omitted.
    clnp = bytes.fromhex("81 0d 01 10 1c 0011 0000 0100 0100") + b"TEST"
    x25 = _DOWN + bytes.fromhex("00 10 07 00")
    (full, short, fragment), _ = _harvest(
        vdlreader.burst(x25 + clnp, x25 + clnp[:-1], x25[:-1] + b"\x10" + clnp), "vdl2"
    )
    decoded = full[1]["decoded"]
    assert decoded["type"] == "ISO 8208" and decoded["channel"] == 7
    assert decoded["atn"] == {
        "protocol": "CLNP",
        "pdu_type": 28,
        "segment_octets": 17,
        "lifetime_s": 8,
    }
    assert "TEST" not in json.dumps(decoded)  # No interpretation of the payload.
    assert decoded["frame_hex"] == (x25 + clnp).hex()
    assert all(not {"atn", "frame_hex"} & row["decoded"].keys() for _, row in (short, fragment))


def _helper(folder, label, text, result):
    _tool(
        folder,
        "decode_acars_apps",
        f"""import os, sys
assert os.environ['LA_JSON'] == '1'
assert sys.argv[1:] == []
assert sys.stdin.read() == {f"d {label} {text}\n"!r}
print({text!r})
print({json.dumps(result)!r})
""",
    )


@pytest.mark.parametrize("mode", ["acars", "vdl2"])
def test_harvest_adsc_positions(tmp_path, monkeypatch, mode):
    monkeypatch.setenv("PATH", str(tmp_path))
    extra = tmp_path / "extra"
    extra.mkdir()
    monkeypatch.setenv("AIRSWEEPER_DECODER_DIR", str(extra))
    text = arinc622()
    iq = (
        acars.burst(text, label="B6")
        if mode == "acars"
        else vdlreader.burst(_embedded(text, label="B6"))
    )
    # The host may not have the helper. The checked packet still exists.
    ((kind, row),), _ = _harvest(iq, mode)
    assert kind == "messages" and "application" not in row["decoded"]
    if mode == "vdl2":
        assert "frame_hex" not in row["decoded"]
    adsc = {
        "err": False,
        "tags": [
            {"basic_report": {"lat": -0.5, "lon": 0.25, "alt": 400}},
            {"predicted_route": {"next_wpt": {"lat": 1, "lon": 2, "alt": 800}}},
        ],
    }
    envelope = {"crc_ok": True, "msg_type": "adsc_msg", "adsc": adsc}
    _helper(extra if mode == "vdl2" else tmp_path, "B6", text, {"arinc622": envelope})
    ((kind, row),), _ = _harvest(iq, mode)
    assert row["decoded"].get("application") == "adsc"
    assert row["decoded"]["arinc622"] == envelope
    assert "ARINC 622 CRC" in row["check"]
    assert kind == "positions" and (row["latitude"], row["longitude"]) == (-0.5, 0.25)
    assert row["decoded"]["altitude_m"] == pytest.approx(121.92)
    ((kind, row),), _ = _harvest(iq, mode, retain=False)
    assert kind == "messages" and not row["decoded"] and "latitude" not in row


@pytest.mark.parametrize(
    ("label", "text", "key", "result"),
    [
        (
            "BA",
            arinc622(cpdlc=True),
            "arinc622",
            {
                "crc_ok": True,
                "cpdlc": {"err": False, "header": {"msg_id": 2}, "msg_elements": [{"dM0": None}]},
            },
        ),
        ("MA", "A0010", "miam", {"file_transfer_abort": {"file_id": 1, "reason": 0}}),
        ("H1", "OHMAVEVTVA==", "ohma", {"err": 0, "version": "1", "text": "TEST"}),
    ],
)
def test_harvest_clear_applications(tmp_path, monkeypatch, label, text, key, result):
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setenv("AIRSWEEPER_DECODER_DIR", str(tmp_path / "missing"))
    _helper(tmp_path, label, text, {key: result})
    ((kind, row),), _ = _harvest(acars.burst(text, label=label), "acars")
    assert kind == "messages" and row["decoded"].get(key) == result


@pytest.mark.parametrize("damage", ["bad-app-crc", "failed-helper", "protected-ohma", "bad-json"])
def test_application_rejection_keeps_link_check(tmp_path, monkeypatch, damage):
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setenv("AIRSWEEPER_DECODER_DIR", str(tmp_path / "missing"))
    label, text = "B6", arinc622()
    if damage == "bad-app-crc":
        _helper(tmp_path, label, text, {"arinc622": {"crc_ok": False, "adsc": {"err": False}}})
    elif damage == "protected-ohma":
        label, text = "H1", "OHMAVEVTVA=="
        _helper(tmp_path, label, text, {"ohma": {"err": 0, "sym_key": [0], "text": "DISCARD"}})
    elif damage == "bad-json":
        _tool(tmp_path, "decode_acars_apps", f"print({text!r}); print('{{')")
    else:
        _tool(tmp_path, "decode_acars_apps", "raise SystemExit(1)")
    ((kind, row),), _ = _harvest(vdlreader.burst(_embedded(text, label=label)), "vdl2")
    assert kind == "messages" and row["passed"] and row["decoded"]["label"] == label
    assert "application" not in row["decoded"] and "DISCARD" not in json.dumps(row)
    assert "frame_hex" not in row["decoded"]
    if damage == "protected-ohma":
        assert "text" not in row["decoded"]


@pytest.mark.parametrize("mode", ["acars", "vdl2"])
@pytest.mark.parametrize("state", ["absent", "no-result", "confirmed"])
@pytest.mark.parametrize(
    ("label", "text", "app", "decoded"),
    [
        pytest.param(
            "MA", "A0010", "miam", {"file_transfer_abort": {"file_id": 1, "reason": 0}}, id="miam"
        ),
        pytest.param(
            "H1", "OHMAVEVTVA==", "ohma", {"err": 0, "version": "1", "text": "TEST"}, id="ohma"
        ),
    ],
)
def test_application_fallback_keeps_envelope(
    tmp_path, monkeypatch, mode, state, label, text, app, decoded
):
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setenv("AIRSWEEPER_DECODER_DIR", str(tmp_path / "missing"))
    if state == "no-result":
        _tool(
            tmp_path,
            "decode_acars_apps",
            f"import sys\nassert sys.stdin.read() == {f'd {label} {text}\n'!r}\nprint({text!r})",
        )
    elif state == "confirmed":
        _helper(tmp_path, label, text, {app: decoded})
    frame = _embedded(text, label=label)
    iq = acars.burst(text, label=label) if mode == "acars" else vdlreader.burst(frame)
    ((kind, row),), _ = _harvest(iq, mode)
    fields = row["decoded"]
    assert kind == "messages" and row["passed"]
    if state == "confirmed":
        assert fields["application"] == app and fields[app] == decoded
        assert fields["text"] == (decoded["text"] if app == "ohma" else text)
        if mode == "acars":
            assert fields["frame_hex"] == frame[12:-1].hex()
            assert fields["layout"] == "ARINC 618 mode through BCS, including parity"
        else:
            assert fields["frame_hex"] == frame.hex()
            assert "layout" not in fields
    else:
        assert not {"application", app} & fields.keys()
        if mode == "acars":
            assert fields.get("text") == text, "checked envelope text lost on application miss"
            assert fields["frame_hex"] == frame[12:-1].hex()
            assert fields["layout"] == "ARINC 618 mode through BCS, including parity"
        else:
            assert not {"text", "frame_hex", "layout"} & fields.keys()
    ((_, private),), _ = _harvest(iq, mode, retain=False)
    assert private["passed"] and private["decoded"] == {}


def test_miam_keeps_structure_and_clear_body(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setenv("AIRSWEEPER_DECODER_DIR", str(tmp_path / "missing"))
    text = "#T2BT-3!!!!!|TEST"
    core = {"version": 2, "pdu_type": 0, "data": {"msg_num": 3, "message": {"text": "TEST"}}}
    _helper(tmp_path, "H1", text, {"miam": {"single_transfer": {"miam_core": core}}})
    frame = _embedded(text)
    ((_, row),), _ = _harvest(vdlreader.burst(frame), "vdl2")
    fields = row["decoded"]
    assert fields["application"] == "miam"
    assert fields["miam"]["single_transfer"]["miam_core"] == core
    assert fields["text"] == "TEST"
    assert fields["frame_hex"] == frame.hex()


@pytest.mark.parametrize("mode", ["acars", "vdl2"])
@pytest.mark.parametrize(
    ("variant", "app_metadata", "body"),
    [
        ("acars", {"label": "ZZ"}, {"text": "INVENTED BODY"}),
        ("non_acars", {"app_id": "TESTID"}, {"octet_string": "00 01 02 03"}),
    ],
)
@pytest.mark.parametrize("damaged", [False, True], ids=["checked", "bad-crc"])
def test_miam_nested_helper_body(tmp_path, monkeypatch, mode, variant, app_metadata, body, damaged):
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setenv("AIRSWEEPER_DECODER_DIR", str(tmp_path / "missing"))
    text = "T00!!!!!|!!!!!"
    pdu = {"version": 2, "pdu_type": 0}
    metadata = {"msg_num": 3, "ack_required": False, variant: app_metadata}
    payload = {**body, **({"err": 16} if damaged else {})}
    parsed = {**pdu, "data": {**metadata, variant: {**app_metadata, "message": payload}}}
    _helper(tmp_path, "MA", text, {"miam": {"single_transfer": {"miam_core": parsed}}})
    iq = (
        acars.burst(text, label="MA")
        if mode == "acars"
        else vdlreader.burst(_embedded(text, label="MA"))
    )
    ((kind, row),), _ = _harvest(iq, mode)
    fields = row["decoded"]
    assert kind == "messages" and row["passed"]
    if damaged:
        assert "miam" not in fields and "application" not in fields, "failed MIAM report retained"
        # A failed application leaves the checked link report. VDL2 does
        # not retain the source text or raw bytes of a known opaque envelope.
        assert all(value not in json.dumps(fields) for value in body.values())
        if mode == "acars":
            assert fields["text"] == text
            assert fields["frame_hex"] == _embedded(text, label="MA")[12:-1].hex()
        else:
            assert not {"text", "frame_hex"} & fields.keys()
    else:
        assert fields["application"] == "miam"
        expected = {**metadata}
        expected[variant] = {**app_metadata, "message": body}
        core = fields["miam"]["single_transfer"]["miam_core"]
        assert core == {**pdu, "data": expected}
        assert core["data"][variant]["message"] == body
        assert fields["text"] == body.get("text", text)
        if mode == "acars":
            assert fields["frame_hex"] == _embedded(text, label="MA")[12:-1].hex()
            assert fields["layout"] == "ARINC 618 mode through BCS, including parity"
        else:
            assert fields["frame_hex"] == _embedded(text, label="MA").hex()
            assert "layout" not in fields


def test_cli_stores_vdl_application(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("OTEL_SDK_DISABLED", "true")
    extra = tmp_path / "extra"
    extra.mkdir()
    monkeypatch.setenv("AIRSWEEPER_DECODER_DIR", str(extra))
    text = arinc622()
    adsc = {"err": False, "tags": [{"basic_report": {"lat": -0.5, "lon": 0.25, "alt": 400}}]}
    _helper(extra, "B6", text, {"arinc622": {"crc_ok": True, "adsc": adsc}})
    iq = vdlreader.burst(_embedded(text, label="B6"))
    iq = np.pad(iq / (2 * np.abs(iq).max()), vdlreader.RATE // 5).astype("c8")
    hz = 136_000_000
    write_scene(tmp_path, "invented", iq, hz, vdlreader.RATE)
    assert (
        cli.main(
            [
                "harvest",
                "--data",
                str(tmp_path),
                "--retain",
                "--channel",
                f"{hz}:24000:packet-vdl2",
                str(tmp_path),
            ]
        )
        == 0
    )
    with closing(sqlite3.connect(tmp_path / "harvest.db")) as db:
        [(protocol, latitude, longitude, altitude, fields)] = db.execute(
            "SELECT m.protocol,p.latitude,p.longitude,p.altitude,m.fields "
            "FROM messages m JOIN positions p ON m.id=p.message"
        )
    assert protocol == "vdl2" and (latitude, longitude) == (-0.5, 0.25)
    assert altitude == pytest.approx(121.92)
    row = json.loads(fields)
    assert {"role": "sender", "scheme": "icao24", "value": "00012D"} in row["parties"]
    assert row["decoded"]["arinc622"]["adsc"] == adsc
