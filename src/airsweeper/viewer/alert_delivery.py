"""One opt-in worker turn for a transactional alert outbox.

The producer must queue a frozen count for the destination in the same
transaction that clears the matching pending counts and waiting flags.
The worker must run independently of new matches. No database transaction
stays open while the listener replies.

Delivery is at least once: a crash after acceptance but before acknowledgement
can repeat a digest. Never recover by adding its count back to a follow, which
may have changed, been read or been deleted since the digest was queued.
"""

import asyncio
import hashlib
import http.client
import random
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import timedelta
from uuid import UUID

from airsweeper.viewer import webhook


@dataclass(frozen=True)
class Claim:
    """A fresh lease token, the original count and the number of previous failures."""

    token: UUID
    count: int
    failures: int


def target(url: str) -> bytes:
    """Bind queued counts to this exact local destination without storing the URL."""
    webhook.destination(url)
    return hashlib.sha256(url.encode()).digest()


async def deliver_one(
    claim: Callable[[bytes], Awaitable[Claim | None]],
    finish: Callable[[UUID, timedelta | None], Awaitable[None]],
    *,
    url: str | webhook.Listener = "",
) -> None:
    """Try one due digest, only when the operator has set a destination.

    claim commits a time-limited lease on the oldest due row for this target.
    finish changes only the row still bearing this token. On success (None)
    it removes the row. On failure it increments failures, sets the next due
    time relative to the database clock and releases the lease. Cancellation
    or a database error leaves the row recoverable when the lease expires.
    """
    if not url:
        return
    if isinstance(url, webhook.Listener) and not (url.ntfy_viewer or url.authorization):
        url = url.url
    digest = await claim(target(url if isinstance(url, str) else url.url))
    if digest is None:
        return
    delay = None
    try:
        await asyncio.to_thread(webhook.send, url, digest.count, "/#/alerts")
    except OSError, http.client.HTTPException:
        # Start at one to two minutes. Limit both the exponent and the jittered
        # delay, not the number of retries, even after a prolonged outage.
        ceiling = min(3600, 120 << min(digest.failures, 5))
        delay = timedelta(seconds=random.randint(ceiling // 2, ceiling))
    await finish(digest.token, delay)
