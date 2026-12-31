"""Read back invented native samples through the continuous and agent paths."""

from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import numpy as np
import pytest

from airsweeper import continuous, sigmf, sources
from airsweeper.agent_pool import Claimed
from airsweeper.config import Radio
from airsweeper.sources.recording_session import RecordingSession
from airsweeper.sources.session import IQChunk, SessionConfig
from airsweeper.sources.synthetic import Synthetic


class Receiver(Synthetic):
    def __init__(self, iq, scale, format_="ci16_le"):
        super().__init__()
        self.iq = iq
        self.scale = scale
        self.format = format_

    def describe(self):
        return replace(super().describe(), format=self.format, full_scale=self.scale)

    def start(self, config):
        self.config = config
        self.offset = 0
        return self

    def __next__(self):
        start = self.offset
        self.offset += 4096
        return IQChunk(start, self.config, self.iq[start : self.offset])

    def stop(self):
        pass


@pytest.fixture
def samples(tmp_path, monkeypatch):
    monkeypatch.setenv("AIRSWEEPER_LOCKS", str(tmp_path / "locks"))
    monkeypatch.setenv("OTEL_SDK_DISABLED", "true")
    return np.arange(-32768, 32768, dtype=np.int16).reshape(-1, 2)


def test_continuous_native(tmp_path, monkeypatch, samples):
    iq = (samples.astype(np.float32) / 32768).reshape(-1).view(np.complex64)
    monkeypatch.setattr(sources, "_driver", lambda radio: Receiver(iq, 0))
    (tmp_path / "config.toml").write_text("""
[storage]
reserve_gb = 0.0
[[radio]]
label = "first"
driver = "synthetic"
rate_hz = 32768
gain = 0
""")
    out = tmp_path / "out"
    out.mkdir()
    assert (
        continuous.main(
            [
                "--data",
                str(tmp_path),
                "--destination",
                str(out),
                "--watch",
                "100000000",
                "1",
                "--passes",
                "1",
            ]
        )
        == 0
    )
    (path,) = out.glob("*.sigmf-meta")
    meta = sigmf.read_meta(path)
    assert meta.format == "ci16_le"
    with sigmf.Reader(out, meta) as reader:
        assert reader.raw(0, meta.samples).tobytes() == samples.astype("<i2").tobytes()
        np.testing.assert_array_equal(reader.read(0, meta.samples), iq)


@pytest.mark.parametrize("fault", [None, "history", "late", "overflow", "negative-zero"])
def test_claimed_history(tmp_path: Path, monkeypatch, samples, fault):
    iq = (samples.astype(np.float32) / 4096).reshape(-1).view(np.complex64)
    if fault == "history":
        iq[8000] = 0.1j
    elif fault == "late":
        iq[-1] = 0.1
    elif fault == "overflow":
        iq[-1] = 8j
    elif fault == "negative-zero":
        iq[-1] = complex(-0.0, 0.5)
    monkeypatch.setattr(sources, "_driver", lambda radio: Receiver(iq, 4096))
    config = SessionConfig(100_000_000, 32768, 0)
    stream = Claimed(Radio("first", "synthetic", rate_hz=32768), config)
    clip = RecordingSession(
        stream, config, epoch=datetime.now(UTC), synthetic=True, max_bytes=5000 * 8
    )
    try:
        next(clip)
        next(clip)
        clip.start_recording(tmp_path)
        for _ in range(6):
            next(clip)
    finally:
        clip.stop()
    (path,) = tmp_path.glob("*.sigmf-meta")
    meta = sigmf.read_meta(path)
    assert (meta.format, meta.full_scale) == (("cf32_le", 1) if fault else ("ci16_le", 4096))
    with sigmf.Reader(tmp_path, meta) as reader:
        assert reader.read(0, meta.samples).tobytes() == iq[8192 - 5000 :].tobytes()


def test_fallback_resets_between_clips(tmp_path, monkeypatch, samples):
    raw = samples.astype(np.uint8).reshape(-1)
    iq = ((raw.astype(np.float32) - 127.5) * (1 / 127.5)).view(np.complex64)
    iq[0] = 0
    monkeypatch.setattr(sources, "_driver", lambda radio: Receiver(iq, 0, "cu8"))
    config = SessionConfig(100_000_000, 32768, 0)
    stream = Claimed(Radio("first", "synthetic", rate_hz=32768), config)
    clip = RecordingSession(stream, config, epoch=datetime.now(UTC), synthetic=True, max_bytes=0)
    try:
        for expected in ("cf32_le", "cu8"):
            clip.start_recording(tmp_path)
            chunk = next(clip)
            meta = clip.stop_recording()
            assert meta is not None and meta.format == expected
            with sigmf.Reader(tmp_path, meta) as reader:
                np.testing.assert_array_equal(reader.read(0, meta.samples), chunk.iq)
        clip.start_recording(tmp_path)
        next(clip)
    finally:
        clip.abort()
    assert len(list(tmp_path.glob("*.sigmf-meta"))) == 2
    assert len(list(tmp_path.glob("*.sigmf-data"))) == 2
