"""Control-plane state for one registered radio agent, without transport or storage.

The receiver selects the agent row and assigns a new generation on registration.
It supplies UTC receipt times, not timestamps from the agent. Keep the last row
on expiry so that retries cannot revive it. Each report replaces all slots.
"""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal

from airsweeper.sources.base import RadioInfo


def _utc(value: datetime) -> datetime:
    if value.utcoffset() is None:
        raise ValueError("expected a time with a UTC offset")
    return value.astimezone(UTC)


@dataclass(frozen=True, slots=True)
class Capabilities:
    """Tuning limits for one logical slot. No driver metadata or device names."""

    low_hz: int
    high_hz: int
    rates: tuple[int, ...]
    usable: float

    @classmethod
    def from_radio(cls, info: RadioInfo) -> Capabilities:
        """Keep the source's preferred sample rate first."""
        return cls(info.low_hz, info.high_hz, info.rates, info.usable)

    def __post_init__(self) -> None:
        if not 0 <= self.low_hz < self.high_hz:
            raise ValueError("invalid tuning range")
        if not self.rates or min(self.rates) <= 0:
            raise ValueError("expected positive sample rates")
        if not 0 < self.usable <= 1:
            raise ValueError("invalid usable fraction")


@dataclass(frozen=True, slots=True)
class Heartbeat:
    """Full inventory in configured slot order. A missing radio leaves a None slot."""

    generation: int
    sequence: int
    slots: tuple[Capabilities | None, ...]

    def __post_init__(self) -> None:
        if self.generation < 1 or self.sequence < 0:
            raise ValueError("invalid registration generation or heartbeat sequence")


@dataclass(frozen=True, slots=True)
class Registration:
    """The last accepted heartbeat. Only registration starts a new generation."""

    report: Heartbeat
    received_at: datetime

    def __post_init__(self) -> None:
        _utc(self.received_at)

    @classmethod
    def register(
        cls, slots: tuple[Capabilities | None, ...], *, at: datetime, previous: Registration | None
    ) -> Registration:
        """Allocate the next generation under the receiver's per-agent lock."""
        if previous and _utc(at) < _utc(previous.received_at):
            raise ValueError("registration predates the last heartbeat")
        generation = previous.report.generation + 1 if previous else 1
        return cls(Heartbeat(generation, 0, slots), at)

    def receive(self, report: Heartbeat, *, at: datetime) -> Registration:
        """Ignore other sessions and retries without extending their lifetime."""
        if report.generation != self.report.generation or report.sequence <= self.report.sequence:
            return self
        if _utc(at) < _utc(self.received_at):
            return self
        return Registration(report, at)

    def health(
        self, *, now: datetime, timeout: timedelta
    ) -> Literal["online", "degraded", "offline"]:
        """Distinguish an agent reporting missing radios from one that fell silent."""
        if timeout <= timedelta(0):
            raise ValueError("expected a positive heartbeat timeout")
        age = _utc(now) - _utc(self.received_at)
        if not timedelta(0) <= age < timeout:
            return "offline"
        if not self.report.slots or None in self.report.slots:
            return "degraded"
        return "online"
