"""An invented carrier on a sample clock. Reads do not wait for wall time.

    radio = SyntheticStream(carrier_hz=100_001_000)
    session = radio.start(SessionConfig(100_000_000, 48_000, 0))
    try:
        before = next(session)
        session.retune(100_002_000)
        after = next(session)
    finally:
        session.stop()

This source models neither tuning delays nor hardware losses. It does not open
any device or change how the demo makes its file recordings.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, replace
from datetime import UTC, datetime

import numpy as np

from airsweeper.sources.base import SourceError
from airsweeper.sources.recording_session import (
    DEFAULT_MAX_BYTES,
    DEFAULT_PRE_TRIGGER_S,
    RecordingSession,
)
from airsweeper.sources.session import IQChunk, SessionConfig, SourceSession
from airsweeper.synth.base import fm


@dataclass(frozen=True, slots=True)
class SyntheticStream:
    """A fixed carrier at one tenth full scale at 0 dB. Gain ranges from -60 to 20 dB."""

    carrier_hz: int
    chunk_samples: int = 16_384
    test_burst: bool = False

    def start(self, config: SessionConfig) -> SourceSession:
        """Start an independent stream at sample zero."""
        if self.carrier_hz <= 0 or self.chunk_samples <= 0:
            raise SourceError("carrier frequency and chunk size must be positive")
        return _Session(self, config)

    def start_recordable(
        self,
        config: SessionConfig,
        *,
        epoch: datetime | None = None,
        pre_trigger_s: float = DEFAULT_PRE_TRIGGER_S,
        max_bytes: int = DEFAULT_MAX_BYTES,
    ) -> RecordingSession:
        """Start a stream with bounded history and optional SigMF recording.

        Call start_recording(folder) and stop_recording() between reads.
        The epoch dates sample zero, not the recording trigger.
        """
        return RecordingSession(
            self.start(config),
            config,
            epoch=epoch or datetime.now(UTC),
            synthetic=True,
            pre_trigger_s=pre_trigger_s,
            max_bytes=max_bytes,
        )


class _Session(Iterator[IQChunk]):
    def __init__(self, source: SyntheticStream, config: SessionConfig) -> None:
        self._source = source
        self._first = 0
        self._phase = 0  # turns in units of 1 / rate_hz
        self._stopped = False
        self._apply(config)

    def _apply(self, config: SessionConfig) -> None:
        if self._stopped:
            raise SourceError("session has stopped")
        if config.centre_hz <= 0 or config.rate_hz <= 0:
            raise SourceError("centre frequency and sample rate must be positive")
        if not -60 <= config.gain <= 20:
            raise SourceError("synthetic gain must be between -60 and 20 dB")
        self._config = config

    def retune(self, centre_hz: int) -> None:
        self._apply(replace(self._config, centre_hz=centre_hz))

    def set_gain(self, gain: float) -> None:
        self._apply(replace(self._config, gain=gain))

    def stop(self) -> None:
        self._stopped = True

    def __next__(self) -> IQChunk:
        if self._stopped:
            raise StopIteration
        config = self._config
        count = self._source.chunk_samples
        offset = self._source.carrier_hz - config.centre_hz
        if 2 * abs(offset) < config.rate_hz:
            # fm integrates from the first element. Seed it with the phase at
            # the boundary, then advance one frequency step per sample.
            steps = np.full(count, offset, dtype=np.float64)
            if self._source.test_burst:
                # A bounded, non-speech FM test burst with quiet guard intervals.
                t = np.arange(count) / config.rate_hz
                for hz in (450, 700, 950, 1200, 1450, 1700):
                    steps += 420 * np.sin(2 * np.pi * hz * t)
            steps[0] = self._phase
            iq = fm(steps, config.rate_hz)
            if self._source.test_burst:
                iq[: count // 4] = 0
                iq[count // 2 :] = 0
            iq *= 0.1 * 10 ** (config.gain / 20)
        else:
            iq = np.zeros(count, dtype=np.complex64)
        iq.flags.writeable = False
        chunk = IQChunk(self._first, config, iq)
        self._phase = (self._phase + count * offset) % config.rate_hz
        self._first += count
        return chunk
