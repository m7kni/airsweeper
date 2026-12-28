"""Only a checked NR broadcast block may name a physical cell."""

import numpy as np
import pytest

from airsweeper.listen_nr_broadcast import read_nr_broadcast
from airsweeper.synth.nr_broadcast import nr_broadcast


@pytest.mark.parametrize("pci", [0, 1, 338, 676, 1007])
def test_checked_block_reports_only_pci(pci: int) -> None:
    iq = nr_broadcast(pci) * np.complex64(-0.2 + 0.3j)
    assert read_nr_broadcast(iq) == {"pci": pci}


def test_wrong_crc_despite_intact_sync_pilots_and_polar_code() -> None:
    assert read_nr_broadcast(nr_broadcast(613, bad_crc=True)) is None


def test_sync_from_another_cell_cannot_name_the_broadcast() -> None:
    iq = nr_broadcast(17)
    # Same primary sequence and pilot positions, different secondary sequence.
    other = nr_broadcast(29)
    iq[1096:1644] = other[1096:1644]
    assert read_nr_broadcast(iq) is None


def test_quiet_noise_short_and_damaged_blocks() -> None:
    iq = nr_broadcast(55)
    assert read_nr_broadcast(np.zeros_like(iq)) is None
    assert read_nr_broadcast(iq[:-1]) is None
    rng = np.random.default_rng(321)
    for _ in range(8):
        noise = rng.normal(size=iq.size) + 1j * rng.normal(size=iq.size)
        assert read_nr_broadcast(noise.astype(np.complex64)) is None
    iq[-548:] = 0
    assert read_nr_broadcast(iq) is None
