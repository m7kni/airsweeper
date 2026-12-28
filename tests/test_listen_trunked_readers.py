"""Invented MPT 1327 and SmartNet IQ through private channel replay."""

from pathlib import Path

import numpy as np
from scipy.signal import resample_poly

from airsweeper.listen import decode_channel
from airsweeper.listen.recordings import Cut, utc
from airsweeper.listen_metadata import normalise
from airsweeper.synth import trunking as tx
from airsweeper.synth.base import fm, gfsk


def _mpt_iq():
    # MPT 1327 sections 5.4 and 5.5.2.1c: GTC and ACKT with extended diversion address.
    def checked(info):
        return info << 16 | tx.mpt_checks(info)

    def gtc(called, caller):
        return (1 << 47) | (3 << 40) | (called << 27) | (37 << 15) | (caller << 2)

    def ackt(caller):
        return (
            (1 << 47) | (3 << 40) | (8189 << 27) | (1 << 26) | (1 << 21) | (6 << 18) | (caller << 5)
        )

    parts = []
    for message, extension in (
        (gtc(8191, 24), None),
        (gtc(31, 25), None),  # Could be either a radio or a group.
        (ackt(26), checked((1 << 20) | (7 << 13) | 19)),
        (ackt(27), checked((7 << 13) | 20)),
        (ackt(28), checked((1 << 20) | (7 << 13) | 21) ^ 1),
        (gtc(8191, 8189), None),  # Special ident, not a radio.
    ):
        parts.extend((tx.bits_of(tx.mpt_system_word(0x1234), 64), tx.bits_of(checked(message), 64)))
        if extension is not None:
            parts.append(tx.bits_of(extension, 64))
    tones = np.repeat(np.where(np.concatenate(parts), 1200.0, 1800.0), 40)
    return fm(1500 * np.sin(2 * np.pi * np.cumsum(tones) / 48_000), 48_000)


def _smartnet_iq():
    idle = tx.smartnet_word(0, 0, 0x2F8)
    damaged = tx.smartnet_word(0x0100, 1, 40)
    damaged[8:] = 0  # Retain word timing and sync, but fail the data check.
    words = [
        idle,
        tx.smartnet_word(24, 0, 0x308),
        tx.smartnet_word(0x0070, 1, 31),  # Analogue group assignment.
        tx.smartnet_word(25, 1, 0x321),
        tx.smartnet_word(0x0080, 1, 32),  # Digital group assignment.
        tx.smartnet_word(26, 0, 0x308),
        tx.smartnet_word(27, 0, 33),  # Private assignment.
        tx.smartnet_word(0x0090, 1, 34),  # Standalone group update, not a new grant.
        tx.smartnet_word(29, 0, 0x308),
        tx.smartnet_word(0x1F05, 0, 35),  # Control-channel broadcast.
        tx.smartnet_word(30, 0, 0x308),
        tx.smartnet_word(0x00A0, 1, 0x300),  # Busy, not a channel number.
        tx.smartnet_word(31, 0, 0x308),
        damaged,
        tx.smartnet_word(0x00B0, 1, 36),  # Not adjacent to a checked grant lead word.
        idle,
        idle,
    ]
    return resample_poly(gfsk(np.concatenate(words), 10, 36_000, 2300.0, 0.5), 4, 3)


def read_frames(folder: Path, mode: str) -> list[dict]:
    rate = 48_000
    iq = _mpt_iq() if mode == "mpt" else _smartnet_iq()
    hz = 440_000_000 if mode == "mpt" else 851_000_000
    cut = Cut(folder / mode, utc("2025-01-05T00:00:00Z"), rate, hz, rate, "ci8", 128, 0, None, ())
    work = folder / f"work-{mode}"
    work.mkdir(mode=0o700)
    return decode_channel(cut, hz, iq, mode, work=work).messages


def test_mpt_control_parties(tmp_path):
    frames = [normalise(row, "mpt", "messages") for row in read_frames(tmp_path, "mpt")]
    assert all(row["passed"] and row["check"] == "MPT BCH and parity" for row in frames)
    parties = {row["decoded"]["ident2"]: row.get("parties", []) for row in frames}
    assert {(p["scheme"], p["role"], p["value"]) for p in parties[24]} == {
        ("mpt-radio", "sender", "3/24"),
        ("mpt-group", "group", "8191"),
    }, "MPT GTC lost its checked caller or all-call group"
    assert parties[25] == [{"scheme": "mpt-radio", "role": "sender", "value": "3/25"}]
    assert {tuple(p[k] for k in ("scheme", "role", "value")) for p in parties[26]} == {
        ("mpt-radio", "sender", "3/26"),
        ("mpt-group", "group", "7/19"),
    }
    assert {tuple(p[k] for k in ("scheme", "role", "value")) for p in parties[27]} == {
        ("mpt-radio", "sender", "3/27"),
        ("mpt-radio", "receiver", "7/20"),
    }
    assert not any(p["value"] == "7/21" for p in parties[28])
    assert parties[8189] == [{"scheme": "mpt-group", "role": "group", "value": "8191"}]


def test_smartnet_control_grants(tmp_path):
    frames = read_frames(tmp_path, "smartnet")
    assert all(row["passed"] and row["check"] == "OSW parity and CRC10" for row in frames)
    words = [row["decoded"] for row in frames]
    grants = {row["channel"]: row["grant"] for row in words if "grant" in row}
    assert grants == {31: "voice-group", 32: "voice-group", 33: "voice-private"}, (
        "SmartNet checked voice assignments were not recognised"
    )
    assert {row["command"] for row in words} >= {34, 35, 36, 0x300}
    assert not any(row["address"] == 0x0100 for row in words)
