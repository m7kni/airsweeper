"""Continuous IQ alongside the file-based Source.capture API.

A driver starts a fresh SourceSession with start(config). One owner reads and
controls it in sequence. Apply changes between reads, never part way through a
chunk. Stop in a finally block, including after SourceError. An unexpected end
of input is an error, not a normal end of iteration.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, field, replace
from typing import Protocol, runtime_checkable

import numpy as np
from numpy.typing import NDArray

from airsweeper.reductions import Reductions


@dataclass(frozen=True, slots=True)
class SessionConfig:
    """Tuning applied to a whole chunk. The sample rate stays fixed until stop."""

    centre_hz: int
    rate_hz: int
    gain: float  # unused (zero) for SDRplay; use reductions instead
    reductions: Reductions | None = None
    # Callback queue policy, not part of the applied tuning.
    recording_buffer: bool = field(default=False, kw_only=True, compare=False)
    # Driver evidence, never a control. RTL-SDR acknowledges a request without readback.
    power: str = field(default="", kw_only=True, compare=False)

    def power_facts(self) -> dict[str, object]:
        """Return only what the driver established, without selection details."""
        if self.power in {"requested", "reset"}:
            return {"bias_t_requested": self.power == "requested", "bias_t_confirmed": False}
        if self.power == "on":
            return {"bias_t_requested": True, "bias_t": True}
        return {"bias_t": False} if self.power == "off" else {}


@dataclass(frozen=True, slots=True, eq=False)
class IQChunk:
    """A non-empty, read-only vector of complex samples safe to keep across reads.

    first is the zero-based sample index since start, including known losses.
    A change of tuning does not reset the clock. On the first chunk after
    a change, discarded counts only samples deliberately flushed or skipped
    while settling. Any further jump marks missing samples.
    """

    first: int
    config: SessionConfig
    iq: NDArray[np.complex64] = field(repr=False)
    discarded: int = 0


@runtime_checkable
class _Readback(Protocol):
    @property
    def config(self) -> SessionConfig: ...


def applied_config(stream: SourceSession, requested: SessionConfig) -> SessionConfig:
    """Use the receiver's gain after start or a successful control, including retune.

    A stream that rounds or limits gain exposes its applied SessionConfig as
    config. Other sources apply gain exactly. Never waive centre or rate checks.
    """
    if isinstance(stream, _Readback):
        return replace(
            requested,
            gain=stream.config.gain,
            reductions=stream.config.reductions,
            power=stream.config.power,
        )
    return requested


class SourceSession(Iterator[IQChunk], Protocol):
    """Rejected controls leave tuning alone. Failed readback ends the session."""

    def retune(self, centre_hz: int) -> None:
        """Use the new centre from the next chunk onwards."""
        ...

    def set_gain(self, gain: float) -> None:
        """Use the new gain from the next chunk onwards."""
        ...

    def stop(self) -> None:
        """End iteration and release resources. Safe to repeat."""
        ...
