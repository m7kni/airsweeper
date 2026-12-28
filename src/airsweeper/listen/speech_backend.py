"""Batch contract and retry policy for local speech queues.

In the SQLite command, [speech].backend selects http (two local models),
parakeet (CPU), cohere (verified GPU) or automatic (private search readings).
Omit it to infer the profile from existing settings. Only the first three
use this queue. Neither the automatic nor the replica queue writes verified
results.

A verified watcher delays transient retries without blocking later calls.
Deadlines belong to that watcher, not the recording. Restarting clears the
delay but not the three-attempt limit. Rejected inputs need a changed call,
a changed profile or an explicit single-call retry after repair.
"""

import secrets
from collections.abc import Iterable
from typing import Protocol

# Status, text, language, timed segments as JSON, trust. A fixed reason code
# denotes a failed attempt. None defers without charging an attempt.
type Reading = tuple[str, str | None, str | None, str, float] | str | None


class SpeechBackend[Row](Protocol):
    """Read clear calls outside a transaction. Leave persistence to the queue."""

    @property
    def batch_size(self) -> int:
        """Maximum number of calls to submit together."""
        ...

    def read(self, rows: list[Row], lock: str | None) -> Iterable[tuple[Row, Reading]]:
        """Yield each input row unchanged with its result, in any order.

        Rows supply the local path as row['mp3']. Raise BlockingIOError on
        resource contention to defer the remaining batch. Configuration
        errors must escape rather than exhaust a whole queue's attempts.
        """
        ...


def retry_delay(attempts: int) -> int:
    """Wait one minute, then two, with jitter within one watcher poll."""
    return (60 if attempts == 1 else 120) + secrets.randbelow(15)


def retryable(reason: str) -> bool:
    """Do not resubmit rejected input until it changes or the operator asks."""
    return reason not in {"invalid_audio", "http_400", "http_413", "http_415", "http_422"}
