"""Checked RDS receptions from an invented multiplex with no programme audio."""

from datetime import UTC, datetime

import numpy as np

from airsweeper import listen
from airsweeper.listen.recordings import Cut
from airsweeper.synth import broadcast
from airsweeper.synth.base import fm

RATE = int(broadcast.RATE)


def _service(monkeypatch, damaged=False):
    original = broadcast._rds_bits

    def bits(count):
        data = original(count)
        if damaged:
            # Two bad check words in one group, with good blocks on either side.
            data[10 * 26 + 25] ^= 1
            data[11 * 26 + 25] ^= 1
        return data

    with monkeypatch.context() as patch:
        patch.setattr(broadcast, "_rds_bits", bits)
        phase = 2 * np.pi * 19000 * np.arange(2 * RATE) / RATE
        multiplex = 6800 * np.sin(phase) + 3000 * broadcast._rds(2)[: len(phase)] * np.cos(
            3 * phase
        )
        return fm(multiplex, RATE)


def test_rds_checks_count_complete_words_once(monkeypatch, tmp_path):
    clean = _service(monkeypatch)
    bad = _service(monkeypatch, damaged=True)
    rows, checks = listen.rds_with_checks(clean, RATE)
    # 2375 bit periods. Differential acquisition clips the first word and
    # the last has fewer than 26 bits. Only the intervening 90 are whole.
    assert checks == (90, 0)
    damaged, checks = listen.rds_with_checks(bad, RATE)
    assert checks == (88, 2)
    clean_fields = {k: v for k, v in rows[0][1].items() if k != "frame_hex"}
    damaged_fields = {k: v for k, v in damaged[0][1].items() if k != "frame_hex"}
    assert clean_fields == {**damaged_fields, "blocks": 90}
    assert damaged[0][1]["blocks"] == 88
    assert set(damaged[0][1]) == {
        "type",
        "blocks",
        "pi",
        "pty",
        "tp",
        "ta",
        "ms",
        "station",
        "di",
        "frame_hex",
    }
    # #1643 AC2: frame_hex lists only the checked data words in wire order.
    assert len(rows[0][1]["frame_hex"]) == 90 * 4
    assert len(damaged[0][1]["frame_hex"]) == 88 * 4
    assert damaged[0][1]["station"] == "TEST FM1" and damaged[0][1]["ms"] is True
    cut = Cut(
        tmp_path / "test",
        datetime(2026, 1, 1, tzinfo=UTC),
        RATE,
        100000000,
        RATE,
        "ci8",
        0,
        0,
        None,
        (),
    )
    batch = listen.decode_channel(cut, cut.centre, bad, "rds", work=tmp_path, channel_rate=RATE)
    (row,) = batch.messages
    assert row["passed"] and row["decoded"] == damaged[0][1]


def test_rds_checks_quiet_and_short_are_not_failed_trials(monkeypatch):
    service = _service(monkeypatch)
    quiet = np.zeros_like(service)
    for iq in (quiet, service[: RATE // 20]):
        assert listen.rds_with_checks(iq, RATE) == ([], (0, 0))
    assert listen.rds_with_checks(service, 48000) == ([], None)
