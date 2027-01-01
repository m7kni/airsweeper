"""Batch contract and retry policy for local speech queues.

In the SQLite command, [speech].backend selects http (two local models),
parakeet (CPU), cohere (verified GPU) or automatic (private search readings).
Omit it to infer the profile from existing settings. Choose openvino or nvidia
for the PostgreSQL replica. Neither replica backend writes verified results.

Each watcher delays transient retries without blocking later calls.
Deadlines belong to that watcher, not the recording. Restarting clears the
delay but not the three-attempt limit. Rejected inputs need a changed call,
a changed profile or an explicit single-call retry after repair.
"""

import secrets
import time
from collections.abc import Callable, Iterable
from typing import Protocol

# Status, text, language, timed segments as JSON, trust. A fixed reason code
# denotes a failed attempt. None defers without charging an attempt.
type Reading = tuple[str, str | None, str | None, str, float] | str | None


MAX_ATTEMPTS = 3
# Unlike these unconditional reasons, the replica scopes rejected text to a model version.
TEXT_REJECTED = "rejected_text"
PERMANENT = ("invalid_audio", "http_400", "http_413", "http_415", "http_422")


class SpeechBackend[Row, Batch = Iterable[tuple[Row, Reading]]](Protocol):
    """Read clear calls outside a transaction. Leave persistence to the queue."""

    @property
    def batch_size(self) -> int:
        """Maximum number of calls to submit together."""
        ...

    def read(self, rows: list[Row], lock: str | None) -> Batch:
        """Pair results with unchanged rows. A timed turn may return an ordered prefix.

        The replica streams asynchronously from a child. Raise BlockingIOError on
        resource contention to defer the remaining batch. Configuration
        errors must escape rather than exhaust a whole queue's attempts.
        """
        ...


def retry_delay(attempts: int) -> int:
    """Wait one minute, then two, with jitter within one watcher poll."""
    return (60 if attempts == 1 else 120) + secrets.randbelow(15)


def retryable(reason: str) -> bool:
    """Do not resubmit rejected input until it changes or the operator asks."""
    return reason != TEXT_REJECTED and reason not in PERMANENT


class Retries[Key]:
    """Delay only committed failures. One-shot commands use the stored budget alone."""

    def __init__(self, watch: bool, clock: Callable[[], float] = time.monotonic):
        self.watch = watch
        self.clock = clock
        self.deadlines: dict[Key, float] = {}

    def expire(self):
        now = self.clock()
        self.deadlines = {k: due for k, due in self.deadlines.items() if due > now}

    def record(self, key: Key, reason: str, attempts: int):
        if self.watch and 0 < attempts < MAX_ATTEMPTS and retryable(reason):
            self.deadlines[key] = self.clock() + retry_delay(attempts)
