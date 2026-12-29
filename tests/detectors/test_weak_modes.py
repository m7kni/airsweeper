"""Invented amateur signals only. No speech or modem weights."""

import pytest

from airsweeper.model import Certainty
from tests.harness import assert_named

MODES = ("ft4", "js8", "ft8", "freedv-rade")


@pytest.mark.parametrize("mode", MODES)
def test_sync_is_distinct(mode: str) -> None:
    observed = assert_named(mode, Certainty.MEASURED, detectors=MODES, rate_hz=600_000)
    assert {f.evidence.type for f in observed.findings if f.evidence} == {mode}
