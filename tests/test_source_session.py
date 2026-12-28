"""Read the streaming API against an invented, fixed-frequency carrier."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import numpy as np
import pytest

from airsweeper import sigmf
from airsweeper.sources.base import SourceError
from airsweeper.sources.recording_session import RecordingSession
from airsweeper.sources.session import SessionConfig
from airsweeper.sources.synthetic_session import SyntheticStream

CARRIER = 100_001_000
START = SessionConfig(100_000_000, 48_000, 0)


def test_retune_and_gain_take_effect_at_chunk_boundaries() -> None:
    stream = SyntheticStream(CARRIER, chunk_samples=53).start(START)
    try:
        before = next(stream)
        stream.set_gain(20)
        louder = next(stream)
        stream.retune(100_002_000)
        lower = next(stream)
    finally:
        stream.stop()

    assert (before.first, louder.first, lower.first) == (0, 53, 106)
    assert before.config == START
    assert louder.config == SessionConfig(100_000_000, 48_000, 20)
    assert lower.config == SessionConfig(100_002_000, 48_000, 20)
    # One turn every 48 samples, then the opposite direction. Check the
    # retained samples too: later reads must not overwrite the first block.
    phase = np.r_[0:106, 106:53:-1] * (2 * np.pi / 48)
    expected = np.exp(1j * phase)
    expected[:53] *= 0.1
    actual = np.concatenate([before.iq, louder.iq, lower.iq])
    np.testing.assert_allclose(actual, expected, atol=1e-6)
    assert not before.iq.flags.writeable


def test_clock_runs_past_ten_minutes_and_out_of_band() -> None:
    stream = SyntheticStream(CARRIER, chunk_samples=997).start(SessionConfig(CARRIER, 4000, 0))
    try:
        stream.retune(CARRIER - 3000)
        for i in range(2410):
            chunk = next(stream)
            assert chunk.first == i * 997
            assert not chunk.iq.any()
        stream.retune(CARRIER)
        back = next(stream)
        assert back.first == 2_402_770
        np.testing.assert_allclose(np.abs(back.iq), 0.1)
    finally:
        stream.stop()


def test_invalid_controls_preserve_stream_and_stop_is_final() -> None:
    radio = SyntheticStream(CARRIER, chunk_samples=1)
    with pytest.raises(SourceError, match="sample rate"):
        radio.start(SessionConfig(CARRIER, 0, 0))
    stream = radio.start(START)
    try:
        assert next(stream).first == 0
        with pytest.raises(SourceError, match="gain"):
            stream.set_gain(float("nan"))
        with pytest.raises(SourceError, match="centre"):
            stream.retune(0)
        second = next(stream)
        assert second.first == 1
        assert second.config == START
        np.testing.assert_allclose(second.iq, 0.1 * np.exp(2j * np.pi / 48))
    finally:
        stream.stop()
    stream.stop()
    assert next(iter(stream), None) is None
    with pytest.raises(SourceError, match="stopped"):
        stream.retune(CARRIER)


def test_record_across_ten_minutes_and_restart_without_losing_a_sample(tmp_path: Path) -> None:
    epoch = datetime(2026, 1, 1, tzinfo=UTC)
    radio = SyntheticStream(CARRIER, chunk_samples=997)
    config = SessionConfig(CARRIER - 137, 1000, 0)
    stream = radio.start_recordable(config, epoch=epoch, max_bytes=1501 * 8 + 7)
    try:
        heard = [next(stream).iq for _ in range(5)]
        stream.start_recording(tmp_path)
        heard.extend(next(stream).iq for _ in range(603))
        first = stream.stop_recording()
        boundary = 608 * 997
        stream.start_recording(tmp_path)
        heard.append(next(stream).iq)
        second = stream.stop_recording()
        assert next(stream).first == boundary + 997
        assert stream.buffer_bytes == 1501 * 8
    finally:
        stream.stop()
    assert stream.buffer_bytes == 0
    continuous = np.concatenate(heard)
    for clip, low, high in (
        (first, 4985 - 1501, boundary),
        (second, boundary - 1501, boundary + 997),
    ):
        assert clip is not None
        meta = sigmf.read_meta(sigmf.meta_path(tmp_path, clip.name))
        assert datetime.fromisoformat(meta.start) == epoch + timedelta(milliseconds=low)
        assert meta.samples == high - low
        assert meta.synthetic and meta.dropped == 0
        assert (tmp_path / meta.file).stat().st_size == (high - low) * 8
        with sigmf.Reader(tmp_path, meta) as reader:
            np.testing.assert_array_equal(reader.read(0, meta.samples), continuous[low:high])


@pytest.mark.parametrize("history", [0, 3, 30])
def test_recording_keeps_only_current_tuning(tmp_path: Path, history: int) -> None:
    stream = SyntheticStream(CARRIER, chunk_samples=7).start_recordable(
        START, pre_trigger_s=history / 48_000
    )
    try:
        stream.start_recording(tmp_path)
        assert stream.stop_recording() is None
        assert not list(tmp_path.iterdir())
        next(stream)
        stream.retune(CARRIER)
        next(stream)
        stream.set_gain(20)
        before = next(stream)
        with pytest.raises(SourceError, match="gain"):
            stream.set_gain(100)
        stream.start_recording(tmp_path)
        with pytest.raises(SourceError, match="stop recording"):
            stream.retune(CARRIER + 1)
        after = next(stream)
    finally:
        stream.stop()
    (path,) = tmp_path.glob("*.sigmf-meta")
    meta = sigmf.read_meta(path)
    assert (meta.centre_hz, meta.gain) == (CARRIER, 20)
    expected = np.concatenate([before.iq[max(0, 7 - history) :], after.iq])
    with sigmf.Reader(tmp_path, meta) as reader:
        np.testing.assert_array_equal(reader.read(0, meta.samples), expected)


def test_missing_chunk_does_not_publish_a_gap_free_clip(tmp_path: Path) -> None:
    source = SyntheticStream(CARRIER, chunk_samples=17).start(START)
    stream = RecordingSession(source, START, epoch=datetime(2026, 1, 1, tzinfo=UTC), synthetic=True)
    try:
        stream.start_recording(tmp_path)
        next(stream)
        next(source)  # simulate a lost chunk before delivery to the recorder
        with pytest.raises(SourceError, match="gap"):
            next(stream)
    finally:
        stream.stop()
    assert not list(tmp_path.glob("*.sigmf-*"))
    assert next(source, None) is None
