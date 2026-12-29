"""Public metadata from invented LTE broadcast waveforms only."""

import numpy as np
import pytest

from airsweeper.listen_lte_broadcast import read_lte_broadcast
from airsweeper.synth.lte_broadcast import lte_broadcast, lte_sib1


@pytest.mark.parametrize(
    ("pci", "index"),
    [(0, 0), (1, 1), (92, 2), (318, 3), (451, 4), (503, 5)],
)
def test_checked_public_fields_only(pci: int, index: int) -> None:
    iq = lte_broadcast(pci, index)
    assert read_lte_broadcast(iq * np.complex64(-0.2j)) == {"pci": pci}


def test_valid_sync_and_coding_do_not_excuse_bad_crc() -> None:
    assert read_lte_broadcast(lte_broadcast(131, 3, bad_crc=True)) is None


@pytest.mark.parametrize("reserved", [6, 7])
def test_reserved_width_even_with_good_crc(reserved: int) -> None:
    assert read_lte_broadcast(lte_broadcast(421, reserved)) is None


def test_quiet_short_and_missing_broadcast() -> None:
    iq = lte_broadcast(310, 4)
    assert read_lte_broadcast(np.zeros_like(iq)) is None
    assert read_lte_broadcast(iq[:-1]) is None
    iq[960:] = 0
    assert read_lte_broadcast(iq) is None


def test_sync_from_another_group_with_same_primary() -> None:
    iq = lte_broadcast(34, 1)
    iq[:960] = lte_broadcast(37, 1)[:960]
    assert read_lte_broadcast(iq) is None


def test_damaged_broadcast_symbol() -> None:
    iq = lte_broadcast(68, 0)
    iq[970:1098] *= -1
    assert read_lte_broadcast(iq) is None


# These three cases were also checked offline, not by this round-trip test.
# pycrate-org/pycrate 5c35da0587416585d537de0d0b646f1ab9a57627 (LGPL-2.1)
# encoded BCCH-DL-SCH-Message as UPER. Zero-pad to 18 bytes, then use
# srsran/srsRAN_4G 9d2aac7dcbc65f3bce8b9f1dd77a6fe631fd477a (AGPL-3.0-or-later)
# CRC24A, LTE turbo encoder and RV0 rate matching. All 1224 bits per case
# matched the descrambled signs from subframe five. Neither tool ships here.
@pytest.mark.parametrize(
    ("pci", "plmn", "tac", "cell_id"),
    [(0, "00101", 42, 0x1234567), (277, "00102", 0xABCD, 0xFAA0011), (503, "00103", 1, 3)],
)
def test_checked_sib1(pci: int, plmn: str, tac: int, cell_id: int) -> None:
    iq = lte_sib1(pci, plmn, tac, cell_id) * np.complex64(0.5 - 0.2j)
    assert read_lte_broadcast(iq, public_fields=True) == {
        "pci": pci,
        "bandwidth_hz": 1_400_000,
        "plmn": plmn,
        "tac": tac,
        "cell_id": cell_id,
    }
    assert read_lte_broadcast(iq[:1920]) == {"pci": pci}
    assert read_lte_broadcast(iq) is None


def test_bad_sib1_crc_despite_valid_coding() -> None:
    iq = lte_sib1(8, "00101", 9, 21, bad_crc=True)
    assert read_lte_broadcast(iq, public_fields=True) == {"pci": 8, "bandwidth_hz": 1_400_000}


def test_missing_truncated_or_damaged_sib1_keeps_mib() -> None:
    iq = lte_sib1(8, "00101", 9, 21)
    basic = {"pci": 8, "bandwidth_hz": 1_400_000}
    assert read_lte_broadcast(iq[:1920], public_fields=True) == basic
    assert read_lte_broadcast(iq[:-1], public_fields=True) == basic
    iq[-128:] *= -1
    assert read_lte_broadcast(iq, public_fields=True) == basic
    iq[-1] = np.nan
    assert read_lte_broadcast(iq, public_fields=True) == basic
    # Leave both sync symbols in place but remove the scheduled data.
    iq[9600 : 9600 + 5 * 137 + 1] = 0
    iq[10560:] = 0
    assert read_lte_broadcast(iq, public_fields=True) == basic


def test_sib1_requires_matching_checked_mib_and_schedule() -> None:
    iq = lte_sib1(8, "00101", 9, 21)
    iq[:1920] = lte_broadcast(8, 0, sfn=144, bad_crc=True)
    assert read_lte_broadcast(iq, public_fields=True) is None
    for pci, index, sfn, width in (
        (8, 1, 144, 3_000_000),
        (11, 0, 144, 1_400_000),
        (8, 0, 148, 1_400_000),
    ):
        iq[:1920] = lte_broadcast(pci, index, sfn=sfn)
        assert read_lte_broadcast(iq, public_fields=True) == {"pci": pci, "bandwidth_hz": width}
