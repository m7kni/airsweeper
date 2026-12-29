"""Continuous live capture with the real service protocol and an invented driver."""

from __future__ import annotations

import os
import time
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from airsweeper.config import Radio
from airsweeper.live.radio import Session
from airsweeper.sources import Locked, lock
from airsweeper.sources.session import SessionConfig
from airsweeper.sources.synthetic import Synthetic
from airsweeper.sources.synthetic_session import SyntheticStream


class Observed(Session):
    def say(self, kind: str, data: bytes = b"", **more: Any) -> None:
        if kind == "recorded":
            self.saved = more

    def _commands(self, patience: float) -> None:
        if patience:
            time.sleep(patience)


@pytest.mark.parametrize("rate", [2_400_000, 10_000_000])
@pytest.mark.parametrize(("rows_per_second", "mean_db"), [(5, -28), (16, -23)])
def test_burst_between_receiver_reads(
    rate: int, rows_per_second: int, mean_db: int, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An isolated 5 ms burst near the end of a row, with unaligned pipe reads."""
    from tests.live.test_dsp import _carrier

    monkeypatch.setenv("AIRSWEEPER_LOCKS", str(tmp_path / "locks"))
    radio = Radio("test", "synthetic", rate_hz=rate)
    held = lock.Live(radio)
    carrier = 100_000_000
    driver = Locked(Synthetic(SyntheticStream(carrier)), held)
    rows: list[dict[str, Any]] = []

    class Listener(Observed):
        def say(self, kind: str, data: bytes = b"", **more: Any) -> None:
            if kind == "spectrum":
                rows.append(more)

    session = Listener(radio, driver, held)
    try:
        order: dict[str, Any] = {"hz": carrier, "mode": "nfm"}
        if rows_per_second == 16:
            order["slot"] = 0
        session.tune(order)
        assert session.stream is not None
        monkeypatch.setattr(session.stream, "ahead", lambda speed: 0)
        iq = np.zeros(rate // rows_per_second, dtype=np.complex64)
        iq[-rate // 200 :] = _carrier(rate // 200, rate)
        raw = (iq.view(np.float32) * 32768).astype("<i2").tobytes()
        for start in range(0, len(raw), 131071):
            session._samples(raw[start : start + 131071])
        peak = max(row["db"][832] for row in rows)
        assert peak >= -18, "short burst missing from the live spectrum"
        assert len(rows) == 1
        assert mean_db - 2 <= rows[0]["mean"][832] <= mean_db + 2
    finally:
        session._quiet()
        driver.close()


def test_live_recording_keeps_the_input_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AIRSWEEPER_LOCKS", str(tmp_path / "locks"))
    radio = Radio("test", "synthetic", rate_hz=256000)
    held = lock.Live(radio)
    carrier = 100_000_000
    invented = SyntheticStream(carrier, 4096)
    driver = Locked(Synthetic(invented), held)
    session = Observed(radio, driver, held)

    def refuse_fifo(*args: object) -> None:
        pytest.fail("continuous live input must not open a named FIFO")

    monkeypatch.setattr(os, "mkfifo", refuse_fifo)
    try:
        tuning = session.tune({"hz": carrier, "mode": "nfm"})
        stream = session.stream
        assert stream is not None
        deadline = time.monotonic() + 5
        while stream.bytes < 4096 * 4 * 3 and time.monotonic() < deadline:
            session._turn()
        assert stream.bytes >= 4096 * 4 * 3
        order = {
            "centre_hz": tuning["centre_hz"],
            "id": "clip",
            "seconds": 1,
            "stem": str(tmp_path / "clip"),
            "part_bytes": 256000 * 4,
        }
        session.record(order)
        assert session.stream is stream
        before = stream.bytes
        while stream.bytes == before and time.monotonic() < deadline:
            session._turn()
        assert stream.bytes > before
        session.stop({"id": "clip", "why": "requested"})
        assert session.stream is stream
        assert session.saved["why"] == "requested"
        actual = np.fromfile(tmp_path / "clip.0.live", "<i2")
        # History from the first sample and the newest live chunk meet exactly once.
        assert actual.nbytes == stream.bytes
        reference = invented.start(SessionConfig(tuning["centre_hz"], 256000, 0))
        blocks = [next(reference).iq for _ in range(stream.bytes // (4096 * 4))]
        expected = np.rint(np.concatenate(blocks).view(np.float32) * 32768).astype("<i2")
        np.testing.assert_array_equal(actual, expected)
    finally:
        session._quiet()
        driver.close()
