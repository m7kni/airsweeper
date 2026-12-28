"""Final frame verdicts on invented UAT channels, independent of packet retention."""

import numpy as np
import pytest
from scipy.signal import resample_poly

from airsweeper import listen_devices, listen_uat
from airsweeper.synth.uat import RATE, aircraft, ground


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


def test_uat_counts_without_retaining_bodies():
    iq = np.concatenate([ground(errors=4), ground(valid=False), aircraft(kind=31, qualifier=7)])
    rows, counts = listen_uat.read_counted(iq, RATE, "uat")
    assert counts == (3, 0)
    assert [(check, data) for _, check, data in rows] == [
        (
            "Reed-Solomon",
            {
                "type": "uat",
                "variant": "fis-b",
                "slot_id": 7,
                "products": [{"product_id": 413, "segmented": False}],
            },
        ),
        ("Reed-Solomon", {"type": "uat", "variant": "ground", "slot_id": 7}),
        (
            "Reed-Solomon",
            {"type": "uat", "variant": "ads-b", "payload_type": 31, "address_qualifier": 7},
        ),
    ]
