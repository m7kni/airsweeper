"""Optional service metrics. Only configured positions and fixed outcomes leave here."""

from __future__ import annotations

import time
from datetime import datetime
from typing import TYPE_CHECKING

from airsweeper.live import records

if TYPE_CHECKING:
    from opentelemetry.metrics import Meter

    from airsweeper.config import Config
    from airsweeper.live.records import Recording


class Metrics:
    """Count service transitions, never individual sample blocks or listener messages."""

    def __init__(self, meter: Meter, config: Config) -> None:
        from opentelemetry.metrics import Observation

        self.slots = {radio.label: i for i, radio in enumerate(config.radios, 1)}
        self.open = meter.create_histogram("radio.live.open.duration", unit="s")
        self.session = meter.create_histogram("radio.live.session.duration", unit="s")
        self.lost = meter.create_counter("radio.live.samples.lost", unit="{sample}")
        self.refusals = meter.create_counter("radio.live.refusals", unit="{request}")
        self.captures = meter.create_counter("radio.live.captures", unit="{capture}")
        self.errors = meter.create_counter("radio.live.save.failures", unit="{attempt}")
        self.pending: dict[str, float] = {}
        # The SDK collects from a different thread. Publish one immutable snapshot.
        self.backlog = (0, 0.0)
        meter.create_observable_gauge(
            "radio.live.captures.waiting",
            callbacks=[lambda _: [Observation(self.backlog[0])]],
            unit="{capture}",
        )

        def age(_):
            count, oldest = self.backlog
            yield Observation(max(0, time.time() - oldest) if count else 0)

        meter.create_observable_gauge("radio.live.oldest.age", callbacks=[age], unit="s")

    def attrs(self, label: str | None) -> dict[str, int]:
        if label in self.slots:
            return {"radio.slot": self.slots[label]}
        return {}

    def refused(self, label: str | None, code: str, recording: bool) -> None:
        reason = (
            code
            if code
            in {"planned", "recording", "not_tuned", "no_room", "fault", "refused", "not_found"}
            else "invalid"
        )
        attrs = self.attrs(label)
        self.refusals.add(1, {**attrs, "radio.reason": reason})
        if recording:
            self.captures.add(1, {**attrs, "radio.outcome": "refused"})

    def waiting(self, one: Recording) -> None:
        if one.id in self.pending:
            return
        try:
            since = datetime.fromisoformat(one.ended or one.asked).timestamp()
        except TypeError, ValueError, OverflowError, OSError:
            since = time.time()
        self.pending[one.id] = since
        self.backlog = len(self.pending), min(self.pending.values())

    def saved(self, one: Recording) -> None:
        self.pending.pop(one.id, None)
        self.backlog = len(self.pending), min(self.pending.values(), default=0.0)
        outcome = {records.COMPLETE: "made", records.PARTIAL: "partial"}.get(one.state, "failed")
        self.captures.add(1, {**self.attrs(one.radio), "radio.outcome": outcome})
