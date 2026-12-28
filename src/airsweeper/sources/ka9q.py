"""Passive F32LE IQ ingress from an existing radiod multicast channel.

HamSCI/ka9q-python dd8507bb (MIT): ChannelInfo, RadiodStream and StreamQuality.
Never discover servers, create channels or change a shared receiver's settings.
"""

from __future__ import annotations

from collections.abc import Callable
from importlib import import_module
from typing import Any

import numpy as np

from airsweeper.config import Radio, check_ka9q
from airsweeper.sources.base import RadioInfo, SourceError
from airsweeper.sources.push import MAX_BLOCK, PushSource
from airsweeper.sources.session import SessionConfig


class Ka9q(PushSource):
    def __init__(self, radio: Radio) -> None:
        check_ka9q(radio)
        self.radio = radio
        self.stream: Any = None
        try:
            self.api = import_module("ka9q")
            if not all(
                hasattr(self.api, key)
                for key in ("ChannelInfo", "RadiodStream", "Encoding", "Ka9qError")
            ):
                raise SourceError("incompatible ka9q-python package")
        except ImportError:
            raise SourceError("install the optional ka9q-python package separately") from None

    def describe(self) -> RadioInfo:
        centre, rate = self.radio.ka9q_centre_hz, self.radio.rate_hz
        half = rate // 2
        return RadioInfo("ka9q", centre - half, centre + half, (rate,), 1.0, (0.0,), "cf32_le")

    def _tune(self, centre_hz: int) -> None:
        if centre_hz != self.radio.ka9q_centre_hz:
            raise SourceError("ka9q receives a fixed channel")

    def _gain(self, gain: float) -> None:
        if gain != 0:
            raise SourceError("ka9q gain belongs to the sender")

    def _begin(self, config: SessionConfig, deliver: Callable[[bytes], None]) -> None:
        self._tune(config.centre_hz)
        self._gain(config.gain)
        radio = self.radio

        def receive(samples: np.ndarray, quality: Any) -> None:
            if (
                quality.batch_gaps
                or quality.total_gaps_filled
                or samples.dtype != np.complex64
                or samples.ndim != 1
                or samples.nbytes > MAX_BLOCK
            ):
                deliver(b"")
            else:
                deliver(samples.tobytes())

        try:
            channel = self.api.ChannelInfo(
                ssrc=radio.ka9q_ssrc,
                preset="iq",
                sample_rate=config.rate_hz,
                frequency=config.centre_hz,
                snr=0.0,
                multicast_address=radio.ka9q_group,
                port=radio.ka9q_port,
                encoding=self.api.Encoding.F32LE,
            )
            self.stream = self.api.RadiodStream(channel, on_samples=receive)
            self.stream.start()
        except AttributeError, TypeError, ValueError, RuntimeError, OSError, self.api.Ka9qError:
            self._end()
            raise SourceError("ka9q could not start IQ reception") from None

    def _end(self) -> None:
        if self.stream is not None:
            stream, self.stream = self.stream, None
            try:
                stream.stop()
            except RuntimeError, OSError, self.api.Ka9qError:
                raise SourceError("ka9q could not stop IQ reception") from None

    def close(self) -> None:
        self._end()
