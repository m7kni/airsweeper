"""Public metadata from invented LTE broadcast waveforms only."""

import numpy as np
import pytest

from airsweeper.listen_lte_broadcast import read_lte_broadcast
from airsweeper.synth.lte_broadcast import lte_broadcast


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
