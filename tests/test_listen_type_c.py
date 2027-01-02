"""Invented clear Type-C outbound common access signalling, NXDN TS 1-E."""

import pytest

from airsweeper.listen import decode_channel
from airsweeper.listen.recordings import Cut, utc
from airsweeper.synth.narrow_voice import cac


@pytest.mark.parametrize("baud", [2400, 4800])
def test_type_c_control(tmp_path, baud):
    words = [
        bytes.fromhex("04 00 20 00 15 00 17 0d 02"),
        bytes.fromhex("05 00 20 00 15 00 17 0d 02"),
        bytes.fromhex("18 00 01 02") + bytes(11) + (0x100401).to_bytes(3),
        bytes.fromhex("1a 00 01 02 04 11 08 12"),
        bytes.fromhex("1b 00 01 09 00 11 00 01 0a 00 12"),
        bytes.fromhex("20 00 01 02 00 15 00 17 01"),
        bytes.fromhex("22 00 01 02 00 15 01"),
        bytes.fromhex("23 00 01 02 00 15"),
        bytes.fromhex("24 00 00 15 00 17 01"),
        bytes(9),
    ]
    hz = 440000000
    cut = Cut(
        tmp_path / "demo", utc("2025-01-01T00:00:00Z"), 48000, hz, 48000, "ci8", 128, 0, None, ()
    )

    def read(damage):
        iq = cac(words, baud, damage=damage)
        return decode_channel(cut, hz, iq, "nxdn-data", work=tmp_path).messages

    rows = read(False)
    assert [row["decoded"]["opcode"] for row in rows] == [4, 5, 24, 26, 27, 32, 34, 35, 36]
    assert all(row["passed"] and row["check"] == "LICH parity and CAC CRC16" for row in rows)
    grant, duplicate, site, cch, neighbours, reg, clear, command, group = [
        row["decoded"] for row in rows
    ]
    assert grant["grant"] == duplicate["grant"] == "voice-group"
    assert (grant["source"], grant["destination"], grant["channel"], grant["ran"]) == (
        21,
        23,
        258,
        7,
    )
    assert site["location_id"] == cch["location_id"] == 258
    assert site["channels"] == [1, 1] and cch["channels"] == [17, 18]
    assert [(a["location_id"], a["channel"]) for a in neighbours["adjacent"]] == [
        (265, 17),
        (266, 18),
    ]
    assert reg["registration"] == "response" and reg["cause"] == 1
    assert reg["radio"] == clear["radio"] == command["radio"] == group["radio"] == 21
    assert reg["talkgroup"] == group["talkgroup"] == 23
    # #1643 AC3: damaged words stay isolated partial_decode rows, never checked.
    damaged = read(True)
    assert damaged and all("partial_decode" in row for row in damaged)
    assert all(row["passed"] is False and row.get("check") is None for row in damaged)
    assert all("frame_hex" in row["decoded"] for row in damaged)
