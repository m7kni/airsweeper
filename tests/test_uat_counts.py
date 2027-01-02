"""Final frame verdicts on invented UAT channels, independent of packet retention."""

import numpy as np
import pytest
from scipy.signal import resample_poly

from airsweeper import listen_devices, listen_uat
from airsweeper.synth.uat import RATE, aircraft, ground
from tests.uat_frames import FIS_B_FRAME, ground_bytes, ground_frame


def test_uat_counts_repeats_and_alternatives():
    # Enough data follows each basic message for the long trial as well.
    short = aircraft(errors=5)
    bad = aircraft(kind=1, errors=12)
    iq = resample_poly(np.concatenate([short, bad, bad, short, aircraft(kind=1)]), 2, 5)
    rows, counts = listen_uat.read_counted(iq, 2_500_000, "uat")
    assert "uat" in listen_uat.COUNTED_MODES
    assert counts == (3, 2)
    assert [fields["payload_type"] for _, _, fields in rows] == [0, 0, 1]
    assert rows == list(listen_uat.read(iq, 2_500_000, "uat"))
    assert [fields for _, _, fields in rows] == [
        row[2] for row in listen_devices.packets(iq, 2_500_000, "uat")
    ]


@pytest.mark.parametrize("iq", [aircraft(errors=10), ground(errors=13)])
def test_uat_counts_rejected_only(iq):
    # The first five good blocks of a damaged uplink are not passes.
    assert listen_uat.read_counted(iq, RATE, "uat") == ([], (0, 1))


@pytest.mark.parametrize(
    "iq",
    [np.zeros(40000, np.complex64), aircraft()[:-600], aircraft(kind=1)[:-600], ground()[:-1000]],
)
def test_uat_counts_quiet_or_incomplete(iq):
    assert listen_uat.read_counted(iq, RATE, "uat") == ([], (0, 0))


def test_uat_counts_with_only_clear_replay_bytes():
    segmented = bytes.fromhex("0000000000002700 0380 06760000000000").ljust(432, b"\0")
    trailing = FIS_B_FRAME[:-1] + b"\x01"
    plain = ground_bytes()
    invalid = ground_bytes(valid=False)
    overrun = ground_bytes(overrun=True)
    iq = np.concatenate(
        [
            ground_frame(FIS_B_FRAME, errors=4),
            ground(),  # An unknown information frame shares this checked uplink.
            ground(valid=False),
            ground(overrun=True),
            aircraft(kind=31, qualifier=7),
            aircraft(qualifier=7, fix=False),
            ground_frame(segmented),
            ground_frame(trailing),
        ]
    )
    rows, counts = listen_uat.read_counted(iq, RATE, "uat")
    assert counts == (8, 0)
    fis_b = {
        "type": "uat",
        "variant": "fis-b",
        "slot_id": 7,
        "products": [{"product_id": 413, "segmented": False}],
    }
    ground_header = {"type": "uat", "variant": "ground", "slot_id": 7}
    assert [(check, data) for _, check, data in rows] == [
        ("Reed-Solomon", {**fis_b, "frame_hex": FIS_B_FRAME.hex()}),
        ("Reed-Solomon", {**fis_b, "frame_hex": plain.hex()}),
        ("Reed-Solomon", {**ground_header, "frame_hex": invalid.hex()}),
        ("Reed-Solomon", {**fis_b, "frame_hex": overrun.hex()}),
        (
            "Reed-Solomon",
            {
                "type": "uat",
                "variant": "ads-b",
                "payload_type": 31,
                "address_qualifier": 7,
                "frame_hex": (
                    bytes([0xFF, 1, 2, 3, 0xE0, 0, 1, 0x80, 0, 1, 5, 0x19]) + bytes(22)
                ).hex(),
            },
        ),
        (
            "Reed-Solomon",
            {
                "type": "uat",
                "variant": "ads-b",
                "payload_type": 0,
                "address_qualifier": 7,
                "nic": 0,
                "frame_hex": (bytes([7, 1, 2, 3]) + bytes(14)).hex(),
            },
        ),
        (
            "Reed-Solomon",
            {
                **fis_b,
                "products": [{"product_id": 413, "segmented": True}],
                "frame_hex": segmented.hex(),
            },
        ),
        (
            "Reed-Solomon",
            {**fis_b, "frame_hex": trailing.hex()},
        ),
    ]
