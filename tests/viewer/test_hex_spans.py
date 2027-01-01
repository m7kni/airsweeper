"""Deterministic byte spans for stored frame bytes, from invented frames."""

from __future__ import annotations

from typing import Any

from airsweeper.viewer.api.items import frame_spans


def _ramses() -> bytes:
    body = b"\xaa\xbb"
    return bytes([0x04, 0x11, 0x22, 0x33, 0x31, 0x08, len(body), *body, 0x00])


def _zwave(length: int, check: int) -> bytes:
    raw = bytearray(length)
    raw[7] = length
    raw[check and -1] = 0
    return bytes(raw)


def _wmbus_a() -> bytes:
    raw = bytearray(19)
    raw[0] = 14
    raw[12] = 0x78
    return bytes(raw)


def _wmbus_b(length: int) -> bytes:
    raw = bytearray(length)
    raw[0] = length - 1
    raw[10] = 0x8C
    return bytes(raw)


def _ax25_addr(call: str, *, last: bool = False, repeated: bool = False) -> bytes:
    name = call.ljust(6)
    ssid = (0x80 if repeated else 0) | (1 if last else 0)
    return bytes([ord(char) << 1 for char in name] + [ssid])


def _ax25() -> bytes:
    addresses = (
        _ax25_addr("EX1") + _ax25_addr("EX2") + _ax25_addr("EX3") + _ax25_addr("EX4", last=True)
    )
    return addresses + b"\x03\xf0hello"


def _named(spans: list[dict[str, Any]]) -> list[tuple[int, int, str, str]]:
    return [(span["start"], span["end"], span["name"], span["group"]) for span in spans]


def test_ramses_spans_cover_header_addresses_opcode_payload_and_checksum() -> None:
    raw = _ramses()
    spans = frame_spans("ramses2", raw)
    assert _named(spans) == [
        (0, 1, "header", "header"),
        (1, 4, "address_0", "address"),
        (4, 6, "opcode", "opcode"),
        (6, 7, "length", "length"),
        (7, 9, "body", "payload"),
        (9, 10, "checksum", "checksum"),
    ]
    assert [span["label"] for span in spans] == [
        "Header",
        "Address 1",
        "Opcode",
        "Body length",
        "Payload",
        "Checksum",
    ]


def test_ramses_with_parameters_and_three_addresses() -> None:
    body = b"\x01"
    head = 0x03  # address mode 0 (three addresses), two parameter octets
    raw = bytes([head, *range(9), 0x11, 0x22, 0x31, 0x08, len(body), *body, 0x00])
    spans = frame_spans("ramses2", raw)
    assert _named(spans) == [
        (0, 1, "header", "header"),
        (1, 4, "address_0", "address"),
        (4, 7, "address_1", "address"),
        (7, 10, "address_2", "address"),
        (10, 12, "parameters", "header"),
        (12, 14, "opcode", "opcode"),
        (14, 15, "length", "length"),
        (15, 16, "body", "payload"),
        (16, 17, "checksum", "checksum"),
    ]


def test_zwave_spans_cover_home_source_flags_length_destination_payload_and_checksum() -> None:
    xor = frame_spans(
        "zwave",
        _zwave(12, 1),
        layout="home, source, flags, sequence, length, destination, body, XOR",
        variant="R2",
    )
    assert _named(xor) == [
        (0, 4, "home", "header"),
        (4, 5, "source", "address"),
        (5, 6, "flags", "control"),
        (6, 7, "sequence", "control"),
        (7, 8, "length", "length"),
        (8, 9, "destination", "address"),
        (9, 11, "payload", "payload"),
        (11, 12, "checksum", "checksum"),
    ]
    crc = frame_spans(
        "zwave",
        _zwave(13, 2),
        layout="home, source, flags, sequence, length, destination, body, CRC-16/AUG-CCITT",
        variant="R3",
    )
    assert [(span["start"], span["end"], span["name"]) for span in crc] == [
        (0, 4, "home"),
        (4, 5, "source"),
        (5, 6, "flags"),
        (6, 7, "sequence"),
        (7, 8, "length"),
        (8, 9, "destination"),
        (9, 11, "payload"),
        (11, 13, "checksum"),
    ]


def test_bidcos_spans_cover_length_header_payload_and_checksum() -> None:
    raw = bytes([12, *range(14)])
    spans = frame_spans("e9ca", raw)
    assert _named(spans) == [
        (0, 1, "length", "length"),
        (1, 10, "header", "header"),
        (10, 13, "payload", "payload"),
        (13, 15, "checksum", "checksum"),
    ]
    assert [span["label"] for span in spans] == [
        "Length",
        "BidCoS header",
        "BidCoS payload",
        "Checksum",
    ]


def test_wmbus_spans_cover_dll_ell_and_tpl_blocks() -> None:
    a = frame_spans("wmbus", _wmbus_a())
    assert _named(a) == [
        (0, 1, "length", "length"),
        (1, 2, "control", "control"),
        (2, 4, "manufacturer", "address"),
        (4, 8, "address", "address"),
        (8, 9, "version", "header"),
        (9, 10, "medium", "header"),
        (10, 12, "header_checksum", "checksum"),
        (12, 13, "ci", "ci"),
        (13, 17, "payload_0", "tpl"),
        (17, 19, "checksum_0", "checksum"),
    ]
    short = frame_spans("wmbus", _wmbus_b(15))
    assert _named(short)[-3:] == [
        (10, 11, "ci", "ci"),
        (11, 13, "payload_0", "ell"),
        (13, 15, "checksum_0", "checksum"),
    ]
    assert [span["label"] for span in short if span["name"] == "payload_0"] == ["ELL payload"]
    long = frame_spans("wmbus", _wmbus_b(131))
    assert _named(long)[-4:] == [
        (11, 126, "payload_0", "ell"),
        (126, 128, "checksum_0", "checksum"),
        (128, 129, "payload_1", "tpl"),
        (129, 131, "checksum_1", "checksum"),
    ]


def test_ax25_and_aprs_spans_cover_addresses_control_pid_and_information() -> None:
    raw = _ax25()
    spans = frame_spans("ax25", raw)
    assert _named(spans) == [
        (0, 7, "destination", "address"),
        (7, 14, "source", "address"),
        (14, 21, "path_1", "address"),
        (21, 28, "path_2", "address"),
        (28, 29, "control", "control"),
        (29, 30, "pid", "control"),
        (30, 35, "information", "payload"),
    ]
    aprs = frame_spans("aprs", raw)
    assert aprs[-1]["label"] == "APRS information"


def test_knx_rf_frames_are_not_wmbus_format_b() -> None:
    block = bytes.fromhex("94 1234 5678 60 0080 01")
    raw = bytes([9 + len(block), 0x44, 0xFF, 0x03, 1, 2, 3, 4, 5, 6]) + block
    assert len(raw) == 19 and raw[0] + 1 == len(raw)
    assert frame_spans("knx-rf", raw) == []
    assert frame_spans("knx-rf", raw, layout="KNX RF Ready, EN 13757 format A") == []
    assert frame_spans("wmbus", raw) == []


def test_decoder_supplied_layout_spans_win_and_invalid_ones_are_dropped() -> None:
    supplied = [
        {"start": 0, "end": 2, "name": "head", "label": "Head", "group": "header"},
        {"start": 2, "end": 4, "name": "body", "label": "Body", "group": "payload"},
        {"start": 3, "end": 99, "name": "outside", "label": "Outside", "group": "other"},
    ]
    assert frame_spans("example", "01020304", supplied=supplied) == supplied[:2]
    assert frame_spans("example", None, supplied=supplied) == []
    assert frame_spans("example", "01020304", supplied=[]) == []
    assert frame_spans("ramses2", "not hex") == []
