from __future__ import annotations

import time
from collections.abc import Callable


def until[T](look: Callable[[], T], seconds: float = 20, what: str = "it") -> T:
    """Wait for something to become true and return it."""
    limit = time.monotonic() + seconds
    while not (found := look()):
        assert time.monotonic() < limit, f"{what} did not happen in {seconds} s"
        time.sleep(0.03)
    return found
