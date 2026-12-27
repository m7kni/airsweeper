from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest

from tests.live.programs import Bench


@pytest.fixture
def bench(tmp_path: Path) -> Iterator[Bench]:
    """Two simulated radios, a data folder for the live service and another for the plan."""
    made = Bench(tmp_path)
    try:
        yield made
    finally:
        made.end()
