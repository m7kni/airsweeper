"""Recover Short LC independently of the traffic sync. Never relay its contents."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path

import numpy as np
import pytest

from airsweeper import listen_dmr
from airsweeper.channel import Channel
from airsweeper.cli import main
from airsweeper.detectors.base import Context
from airsweeper.detectors.dmr_short_lc import ShortLink
from airsweeper.model import Candidate, Certainty, Evidence, Span
from airsweeper.synth.base import IQ
from airsweeper.synth.dmr_data import short_control
from airsweeper.synth.dmr_short_lc import without_sync
from airsweeper.synth.fourfsk import make_dmr_base
from airsweeper.synth.scene import write_scene
from tests.harness import assert_named, evidence


def test_common_channel_without_burst_sync() -> None:
    observed = assert_named("dmr-short-lc", Certainty.DECODED, detectors=["dmr-short-lc"])
    result = evidence(observed, "dmr-short-lc")
    assert result and not result.content
    assert result.facts == {"check": "Four TACT, BPTC(68,36) and CRC-8", "symbol_rate": 4800}


@pytest.mark.parametrize("rate", [5_000_000, 10_000_000])
def test_short_control_when_the_survey_resolves_the_guard_dips(rate: int) -> None:
    assert_named(
        "dmr-short-lc",
        Certainty.DECODED,
        snr_db=15,
        seed=200,
        detectors=["dmr-short-lc"],
        rate_hz=rate,
    )


def test_harvest_keeps_only_the_check(tmp_path: Path) -> None:
    centre = 410_000_000
    iq = without_sync(np.random.default_rng(1), 1)
    write_scene(tmp_path, "common", 0.2 * iq, centre, 48_000)
    args = ["harvest", "--data", str(tmp_path), "--retain"]
    for reader in ("packet-dmr", "dmr-short-lc"):
        args.extend(["--channel", f"{centre}:12500:{reader}"])
    assert main([*args, str(tmp_path)]) == 0
    with closing(sqlite3.connect(tmp_path / "harvest.db")) as db:
        query = "SELECT decoder, passed, text, raw, fields FROM messages"
        ((reader, passed, text, raw, fields),) = db.execute(query)
        assert reader == "dmr-short-lc" and passed
        assert not text and not raw
        result = json.loads(fields)
        assert result["timing"] == "window"
        assert set(result["decoded"]) == {"check", "symbol_rate"}


def examine(iq: IQ, *, split: bool = False) -> list[Evidence]:
    seconds = len(iq) / 48_000
    pieces = (Span(0, 0.12), Span(1, 1.12)) if split else (Span(0, seconds),)
    candidate = Candidate(0, -6250, 6250, 0, 18, 20, 1, pieces)
    subject = Channel(candidate, 48_000, iq, pieces, 0.01)
    return list(ShortLink().examine(subject, Context(0, 48_000, seconds)))


@pytest.mark.parametrize("word", [0, 1 << 24, 7 << 24 | 42], ids=["null", "activity", "unknown"])
def test_checked_short_control_without_site_fields(word: int) -> None:
    # ETSI TS 102 361-2 table B.3: Null Message and Activity Update.
    iq = short_control(np.random.default_rng(1), word)
    assert not listen_dmr.read(iq, 48_000)[0]
    (result,) = examine(iq)
    assert result.certainty == Certainty.DECODED and not result.content
    assert result.facts == {"check": "Four TACT, BPTC(68,36) and CRC-8", "symbol_rate": 4800}


def test_null_requires_real_fragments() -> None:
    for damage in ("crc", "tact", "parity"):
        assert not examine(short_control(np.random.default_rng(1), 0, damage=damage))
    # A steady carrier has no alternating TACT, even if all the payload bits slice to zero.
    assert not examine(np.ones(48_000, dtype=np.complex64))


@pytest.mark.parametrize("damage", ["crc", "tact", "parity"])
def test_reject_invalid_short_control(damage: str) -> None:
    assert not examine(without_sync(np.random.default_rng(35), 1, damage=damage))


def test_offset_and_polarity_but_no_join_across_a_gap() -> None:
    iq = without_sync(np.random.default_rng(28), 0.24).conj()
    iq *= np.exp(2j * np.pi * 710 * np.arange(iq.size) / 48_000)
    assert examine(iq)
    assert not examine(iq, split=True)


def test_reject_unrelated_traffic_and_noise() -> None:
    rng = np.random.default_rng(376)
    assert not examine(make_dmr_base(rng, 1.5))
    noise = rng.standard_normal((48_000, 2), np.float32).view(np.complex64).ravel()
    assert not examine(noise)


@pytest.mark.parametrize("inverted", [False, True])
def test_short_control_between_repeated_control_blocks(
    monkeypatch: pytest.MonkeyPatch, inverted: bool
) -> None:
    from airsweeper.synth import dmr_data, fourfsk

    # Replace idle traffic with identical control blocks whose symbols favour
    # one side of the carrier. Only the sync gives an unbiased centre.
    monkeypatch.setattr(dmr_data, "DATA_IDLE", fourfsk.CSBK)
    monkeypatch.setattr(dmr_data, "IDLE", fourfsk.csbk(17, np.zeros(64, np.uint8)))
    rng = np.random.default_rng(5)
    iq = short_control(rng, 1 << 24)
    iq += 0.25 * rng.standard_normal((iq.size, 2), np.float32).view(np.complex64).ravel()
    iq *= np.exp(2j * np.pi * 410 * np.arange(iq.size) / 48_000)
    (result,) = examine(iq.conj() if inverted else iq)
    assert result.certainty == Certainty.DECODED and not result.content
