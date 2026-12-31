"""Only configured labels can be claimed, always below a scheduled recording."""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from contextlib import closing
from dataclasses import replace

from airsweeper import sources
from airsweeper.config import Radio
from airsweeper.plan import reach
from airsweeper.roving import IncompatibleTuning, Tuner
from airsweeper.sources import SourceError, lock
from airsweeper.sources.session import IQChunk, SessionConfig, applied_config


class Claimed(Iterator[IQChunk]):
    """An exclusive live claim for one input, never a pre-empting planned claim."""

    def __init__(
        self, radio: Radio, config: SessionConfig, *, sweep_end: int | None = None
    ) -> None:
        if radio.rate_hz and config.rate_hz != radio.rate_hz:
            raise IncompatibleTuning("sample rate differs from the configured radio rate")
        self._held = lock.Live(radio)
        try:
            self._owner = sources.open_source(radio, live=self._held)
        except OSError as error:
            raise SourceError("receiver unavailable") from error
        self._closed = False
        try:
            info = self.native_info = self._owner.describe()
            self._held.publish(info)
            self._low, self._high = reach(radio, info)
            self._check(config.centre_hz)
            if sweep_end is not None:
                self._check(sweep_end)
            self.usable = round(info.usable_hz(config.rate_hz))
            self._stream = self._owner.start(config)
            self.config = applied_config(self._stream, config)
        except OSError as error:
            self._owner.close()
            raise SourceError("receiver unavailable") from error
        except BaseException:
            self._owner.close()
            raise

    def _check(self, centre_hz: int) -> None:
        if not self._low <= centre_hz <= self._high:
            raise IncompatibleTuning("frequency outside configured radio coverage")

    def __next__(self) -> IQChunk:
        if self._closed:
            raise StopIteration
        if self._held.wanted():
            raise SourceError("planned recording needs this radio")
        try:
            return next(self._stream)
        except OSError as error:
            raise SourceError("receiver lost while streaming") from error

    def retune(self, centre_hz: int) -> None:
        self._check(centre_hz)
        self._stream.retune(centre_hz)
        self.config = applied_config(self._stream, replace(self.config, centre_hz=centre_hz))

    def set_gain(self, gain: float) -> None:
        self._stream.set_gain(gain)
        self.config = applied_config(self._stream, replace(self.config, gain=gain))

    def stop(self) -> None:
        if not self._closed:
            self._closed = True
            self._owner.close()


class Pool:
    """Re-evaluate presence and reservations at each dispatch, never by USB order."""

    def __init__(self, radios: Sequence[Radio], pinned: str = "") -> None:
        self.known = {r.label: r for r in radios}
        self.pinned = pinned
        if not self.known:
            raise ValueError("--configured needs explicit [[radio]] settings")
        if pinned and pinned not in self.known:
            raise ValueError("unknown pinned radio")

    def inventory(self) -> Iterator[dict[str, object]]:
        """Probe only the configured receivers. Never emit serials or device arguments."""
        for radio in self.known.values():
            try:
                with closing(sources.open_source(radio, live=lock.Live(radio))) as owner:
                    info = owner.describe()
                    yield {"radio": radio.label, "streaming": owner.streaming, "rates": info.rates}
            except lock.Refused:
                yield {"radio": radio.label, "unavailable": True}
            except OSError, SourceError:
                yield {"radio": radio.label, "offline": True}

    def tuners(self, entries: Sequence[Tuner]) -> list[Tuner]:
        """A watchlist can narrow access but cannot override a configured antenna."""
        available = []
        for tuner in entries:
            radio = self.known.get(tuner.label)
            if radio is None:
                raise ValueError(f"unknown watchlist tuner {tuner.label}")
            if radio.antenna and radio.antenna != tuner.antenna:
                raise ValueError(f"antenna mismatch for {tuner.label}")
            if tuner.label == self.pinned or tuner.pinned or tuner.reserved:
                continue
            try:
                keys = lock.keys(radio)
                if len(keys) != 1 or lock.claims(keys[0]):
                    continue
            except SourceError, OSError:
                continue
            if tuner.gain is None and not isinstance(radio.gain, str):
                tuner = replace(tuner, gain=radio.gain)
            available.append(tuner)
        return available

    def start(self, tuner: Tuner, config: SessionConfig) -> Claimed:
        return Claimed(self.known[tuner.label], config)
