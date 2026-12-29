"""Read the streaming API against an invented, fixed-frequency carrier."""

from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Event

import numpy as np
import pytest

from airsweeper import sigmf
from airsweeper.sources.base import RadioInfo, SourceError
from airsweeper.sources.push import PushSource
from airsweeper.sources.recording_session import RecordingSession
from airsweeper.sources.session import SessionConfig
from airsweeper.sources.synthetic import Synthetic
from airsweeper.sources.synthetic_session import SyntheticStream

CARRIER = 100_001_000
START = SessionConfig(100_000_000, 48_000, 0)


def test_driver_owns_only_one_open_session() -> None:
    driver = Synthetic(SyntheticStream(CARRIER, 8))
    first = driver.start(START)
    assert next(first).first == 0
    replacement = driver.start(START)
    assert next(first, None) is None
    assert next(replacement).first == 0
    driver.close()
    assert next(replacement, None) is None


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


class _CallbackRadio(PushSource):
    """Feed the real settling queue with an invented carrier, one callback at a time."""

    def describe(self) -> RadioInfo:
        return RadioInfo("synthetic", 1, 200_000_000, (1000,), 1.0, (0, 10), "cf32_le")

    def _begin(self, config: SessionConfig, deliver: Callable[[bytes], None]) -> None:
        self.carrier = SyntheticStream(CARRIER, chunk_samples=57).start(config)
        self.deliver = deliver

    def emit(self) -> np.ndarray:
        iq = next(self.carrier).iq
        self.deliver(iq.tobytes())
        return iq

    def _tune(self, centre_hz: int) -> None:
        self.carrier.retune(centre_hz)

    def _gain(self, gain: float) -> None:
        self.carrier.set_gain(gain)

    def _end(self) -> None:
        self.carrier.stop()


@pytest.mark.parametrize("control", ["retune", "gain"])
@pytest.mark.parametrize("immediate", [False, True])
def test_record_after_idle_settling(tmp_path: Path, control: str, immediate: bool) -> None:
    epoch = datetime(2026, 1, 1, tzinfo=UTC)
    config = SessionConfig(CARRIER - 137, 1000, 0)
    radio = _CallbackRadio()
    stream = RecordingSession(
        radio.start(config), config, epoch=epoch, synthetic=True, max_bytes=11 * 8
    )
    try:
        radio.emit()
        assert next(stream).first == 0  # initial settling precedes the session clock
        radio.emit()  # queued old tuning, discarded by the control
        if control == "retune":
            stream.retune(CARRIER)
        else:
            stream.set_gain(10)
        if immediate:
            stream.start_recording(tmp_path)
        settled = radio.emit()[50:]
        assert next(stream).first == 114  # 7 kept, 57 queued, 50 settling
        if not immediate:
            stream.start_recording(tmp_path)
        following = radio.emit()
        assert next(stream).first == 121
        clip = stream.stop_recording()
        stream.start_recording(tmp_path)
        ring = stream.stop_recording()
    finally:
        stream.stop()
    for saved, first, expected in (
        (clip, 114, np.concatenate([settled, following])),
        (ring, 167, following[-11:]),
    ):
        assert saved is not None
        meta = sigmf.read_meta(sigmf.meta_path(tmp_path, saved.name))
        assert datetime.fromisoformat(meta.start) == epoch + timedelta(milliseconds=first)
        assert meta.samples == expected.size
        assert (meta.centre_hz, meta.gain) == (
            (CARRIER, 0) if control == "retune" else (CARRIER - 137, 10)
        )
        with sigmf.Reader(tmp_path, meta) as reader:
            np.testing.assert_array_equal(reader.read(0, meta.samples), expected)


@pytest.mark.parametrize("control", ["retune", "gain"])
def test_callback_transition_accounts_for_inflight_iq(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, control: str
) -> None:
    epoch = datetime(2026, 1, 1, tzinfo=UTC)
    config = SessionConfig(CARRIER - 137, 1000, 0)
    radio = _CallbackRadio()
    raw = radio.start(config)
    stream = RecordingSession(raw, config, epoch=epoch, synthetic=True, max_bytes=11 * 8)
    entered, release, tuning, changed = Event(), Event(), Event(), Event()
    put = raw.blocks.put_nowait

    def paused(data: bytes) -> None:
        # The callback has already selected the queue, but not inserted the block.
        entered.set()
        assert release.wait(5)
        put(data)

    def change() -> None:
        tuning.set()
        if control == "retune":
            stream.retune(CARRIER)
        else:
            stream.set_gain(10)
        changed.set()

    try:
        radio.emit()
        assert next(stream).first == 0
        with ThreadPoolExecutor(max_workers=2) as pool:
            monkeypatch.setattr(raw.blocks, "put_nowait", paused)
            callback = pool.submit(radio.emit)
            try:
                assert entered.wait(5)
                transition = pool.submit(change)
                assert tuning.wait(5)
                # Allow an unsynchronised switch to finish before releasing the
                # old insertion. A synchronised switch waits for that insertion.
                changed.wait(0.25)
            finally:
                release.set()
            callback.result(timeout=5)
            transition.result(timeout=5)
        radio.emit()  # queued between the two controls
        if control == "retune":
            stream.set_gain(10)
        else:
            stream.retune(CARRIER)
        stream.start_recording(tmp_path)
        expected = radio.emit()[50:]
        chunk = next(stream)
        assert chunk.first == 171  # 7 retained, two blocks of 57 flushed, 50 settling
        assert chunk.discarded == 164
        assert chunk.config == SessionConfig(CARRIER, 1000, 10)
        following = radio.emit()
        second = next(stream)
        assert (second.first, second.discarded) == (178, 0)
        saved = stream.stop_recording()
        assert saved is not None
        meta = sigmf.read_meta(sigmf.meta_path(tmp_path, saved.name))
        assert datetime.fromisoformat(meta.start) == epoch + timedelta(milliseconds=171)
        assert meta.samples == 64
        with sigmf.Reader(tmp_path, meta) as reader:
            np.testing.assert_array_equal(reader.read(0, 64), np.concatenate([expected, following]))
    finally:
        stream.stop()


def test_callback_can_run_during_driver_control_and_retired_queue_drain(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    radio = _CallbackRadio()
    raw = radio.start(SessionConfig(CARRIER, 1000, 0))
    tune, get = radio._tune, raw.blocks.get_nowait
    fresh = []
    try:
        radio.emit()
        next(raw)
        with ThreadPoolExecutor(max_workers=1) as pool:

            def tuning(centre: int) -> None:
                # A driver can wait for its callback before returning from tune.
                pool.submit(radio.emit).result(timeout=5)
                tune(centre)

            def drain() -> bytes:
                # The next callback must already reach the new queue.
                fresh.append(pool.submit(radio.emit).result(timeout=5))
                return get()

            monkeypatch.setattr(radio, "_tune", tuning)
            monkeypatch.setattr(raw.blocks, "get_nowait", drain)
            raw.retune(CARRIER - 137)
        after = next(raw)
        assert (after.first, after.discarded) == (114, 107)
        np.testing.assert_array_equal(after.iq, fresh[0][50:])
        queued = radio.emit()
        with pytest.raises(SourceError, match="gain"):
            raw.set_gain(100)
        unchanged = next(raw)
        assert (unchanged.first, unchanged.discarded, unchanged.config) == (121, 0, after.config)
        np.testing.assert_array_equal(unchanged.iq, queued)
    finally:
        raw.stop()


@pytest.mark.parametrize("fault", ["overflow", "invalid"])
def test_callback_transition_preserves_reported_loss(tmp_path: Path, fault: str) -> None:
    config = SessionConfig(CARRIER, 1000, 0)
    radio = _CallbackRadio()
    raw = radio.start(config)
    stream = RecordingSession(raw, config, epoch=datetime(2026, 1, 1, tzinfo=UTC), synthetic=True)
    try:
        radio.emit()
        next(stream)
        if fault == "overflow":
            for _ in range(raw.blocks.maxsize + 1):
                radio.emit()
        else:
            radio.deliver(b"")
        stream.retune(CARRIER - 100)
        stream.set_gain(10)
        stream.start_recording(tmp_path)
        radio.emit()
        with pytest.raises(SourceError, match="lost"):
            next(stream)
    finally:
        stream.stop()
    assert not list(tmp_path.glob("*.sigmf-*"))


@pytest.mark.parametrize("fault", ["loss", "backwards", "recording"])
def test_idle_settling_does_not_mask_clock_errors(tmp_path: Path, fault: str) -> None:
    config = SessionConfig(CARRIER, 1000, 0)
    radio = _CallbackRadio()
    raw = radio.start(config)
    stream = RecordingSession(raw, config, epoch=datetime(2026, 1, 1, tzinfo=UTC), synthetic=True)
    try:
        radio.emit()
        next(stream)
        if fault == "recording":
            stream.start_recording(tmp_path)
            # An unexpected driver change returns to the same tuning but skips IQ.
            raw.set_gain(10)
            raw.set_gain(0)
        else:
            stream.set_gain(10)
            if fault == "loss":
                radio.emit()
                next(raw)  # the first settled chunk never reached the recorder
            else:
                raw.first = 0  # receiver clock restarted
        radio.emit()
        with pytest.raises(SourceError, match="gap"):
            next(stream)
    finally:
        stream.stop()
    assert not list(tmp_path.glob("*.sigmf-*"))
