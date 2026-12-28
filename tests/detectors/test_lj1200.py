"""Name LJ1200 tower trains from two checked rows on one grid, and keep no command or address."""

from __future__ import annotations

import numpy as np
import pytest

from airsweeper.channel import Channel
from airsweeper.detectors.base import Context
from airsweeper.detectors.lj1200 import Tower
from airsweeper.model import Candidate, Certainty, Evidence, Span
from airsweeper.synth.base import IQ
from airsweeper.synth.lj1200 import tower
from tests.harness import assert_named, evidence

# The fixed vectors of tests/test_listen_lj1200.py: two CRC rows, then the BCH layout.
COMMAND = bytes.fromhex("550f1234289abcde2000")
SITE = bytes.fromhex("550f1234800ffabc5dec")
BCH = bytes.fromhex("550f40048d159e2763d6")
# One wrong function bit. A wrong last bit could be lost to a slip of the other symbol clock.
BAD = COMMAND[:4] + b"\x38" + COMMAND[5:]


def examine(iq: IQ, rate: int = 48_000) -> list[Evidence]:
    span = Span(0, len(iq) / rate)
    candidate = Candidate(0, -4000, 4000, 0, 20, 20, 1, (span,))
    subject = Channel(candidate, rate, iq, (span,), 1e-6)
    return list(Tower().examine(subject, Context(0, rate, span.stop)))


@pytest.mark.parametrize("snr_db", [20.0, 10.0])
def test_a_tower_is_named_among_all_detectors(snr_db: float) -> None:
    observed = assert_named("lj1200", Certainty.DECODED, snr_db, seconds=3)
    found = evidence(observed, "lj1200")
    assert found and not found.content
    assert set(found.facts) == {"frames"}


@pytest.mark.parametrize(("rate", "baud"), [(48_000, 1200), (25_000, 1190.25)])
def test_only_checked_rows_count(rate: int, baud: float) -> None:
    [found] = examine(tower([COMMAND, BAD, BCH, BAD, SITE], baud, rate), rate)
    assert (found.type, found.certainty) == ("lj1200", Certainty.DECODED)
    assert found.facts == {"frames": 3}


def test_the_farthest_partner_is_ten_rows_away() -> None:
    assert examine(tower([COMMAND, *[BAD] * 9, SITE], 1190.25))
    assert not examine(tower([COMMAND, *[BAD] * 10, SITE], 1190.25))


def test_reject_one_row_and_rows_off_the_grid() -> None:
    assert not examine(tower([COMMAND]))
    assert not examine(tower([COMMAND, b"\x55" * 5, SITE]))


def test_reject_failed_checks_and_noise() -> None:
    assert not examine(tower([BAD] * 10))
    rng = np.random.default_rng(1200)
    assert not examine(rng.permutation(tower([COMMAND, SITE] * 5)))
    assert not examine(rng.standard_normal((240_000, 2), np.float32).view(np.complex64).ravel())
