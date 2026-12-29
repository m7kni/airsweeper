"""Invented narrow FM tones and a carrier through one pinned 10 MS/s source."""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path

import numpy as np
import pytest
from scipy import fft

from airsweeper import cli, sigmf
from airsweeper.pinned import Monitor, Pinned
from airsweeper.sources.base import SourceError
from airsweeper.sources.session import IQChunk, SessionConfig
from airsweeper.sources.synthetic_session import SyntheticStream
from airsweeper.synth.base import fm

CENTRE = 100_000_000
CONFIG = SessionConfig(CENTRE, 10_000_000, 0)
CHANNELS = (CENTRE - 1_000_000, CENTRE + 2_000_000, CENTRE + 3_000_000)


class Scene(Iterator[IQChunk]):
    def __init__(self) -> None:
        self.radio = SyntheticStream(CHANNELS[2] + 1000, 100_000).start(CONFIG)

    def __next__(self) -> IQChunk:
        chunk = next(self.radio)
        iq = chunk.iq.copy()
        # Each 10 ms chunk spans a whole number of modulating and carrier cycles.
        t = np.arange(iq.size) / CONFIG.rate_hz
        for carrier, tone in zip(CHANNELS[:2], (700, 1300), strict=True):
            hz = carrier - CENTRE + 2000 * np.sin(2 * np.pi * tone * t)
            iq += 0.04 * fm(hz, CONFIG.rate_hz)
        iq.flags.writeable = False
        return IQChunk(chunk.first, CONFIG, iq)

    def stop(self) -> None:
        self.radio.stop()

    def retune(self, centre_hz: int) -> None:
        self.radio.retune(centre_hz)

    def set_gain(self, gain: float) -> None:
        self.radio.set_gain(gain)


def test_pinned_shared_forward(monkeypatch: pytest.MonkeyPatch) -> None:
    count = 0
    forward = fft.fft

    def measured(iq):
        nonlocal count
        count += 1
        return forward(iq)

    monkeypatch.setattr(fft, "fft", measured)
    rows: list[Monitor] = []
    bus = Pinned(Scene(), CONFIG, CHANNELS, rows.append, limit=12)
    try:
        clips = list(bus)
    finally:
        bus.stop()
    assert count == len(rows) == len(clips) == 10
    assert [c.first for c in clips] == list(range(0, 3840, 384))
    for row in rows:
        assert abs(np.argmax(row.db) / len(row.db) - 0.8001) < 0.001
    for index, tone in enumerate((700, 1300)):
        pcm = np.frombuffer(b"".join(row.pcm[index] for row in rows), "<i2")
        assert len(pcm) == 1920
        assert np.argmax(abs(np.fft.rfft(pcm[320:]))) * 10 == tone
    narrow = np.concatenate([c.iq for c in clips])
    assert len(narrow) == 3840
    assert np.argmax(abs(np.fft.fft(narrow))) == 120  # 1 kHz over 120 ms
    np.testing.assert_allclose(abs(narrow[128:-128]), 0.1, atol=0.0001)


def test_gap_is_not_silence() -> None:
    source = Scene()
    bus = Pinned(source, CONFIG, CHANNELS, lambda row: None)
    try:
        next(bus)
        next(source)
        with pytest.raises(SourceError, match="gap"):
            next(bus)
    finally:
        bus.stop()


@pytest.mark.parametrize("packed", [False, True])
def test_agent_pinned(tmp_path: Path, capsys: pytest.CaptureFixture[str], packed: bool) -> None:
    args = [
        "agent",
        "--synthetic",
        "--data",
        str(tmp_path),
        "--rate-hz",
        "10000000",
        "--carrier-hz",
        str(CHANNELS[2]),
        "--pinned",
        *map(str, CHANNELS),
    ]
    if packed:
        args.append("--packed-real")
    assert cli.main(args) == 0
    *rows, result = [json.loads(s) for s in capsys.readouterr().out.splitlines()]
    assert all(row["db"] and all(row["pcm"]) for row in rows)
    path = tmp_path / "recordings" / result["file"]
    meta = sigmf.read_meta(path.with_suffix(".sigmf-meta"))
    assert meta.centre_hz == CHANNELS[2] and meta.rate_hz == 32000
    assert meta.samples == result["samples"] == 1678
    np.testing.assert_allclose(abs(np.fromfile(path, "<c8")[128:-128]), 0.1, atol=0.0001)
