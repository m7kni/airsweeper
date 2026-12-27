"""Radio locks of the tests never meet those of the machine."""

from __future__ import annotations

import os
from collections.abc import Iterator

import pytest


@pytest.fixture(scope="session", autouse=True)
def radio_locks(tmp_path_factory: pytest.TempPathFactory) -> Iterator[None]:
    with pytest.MonkeyPatch.context() as patch:
        if "AIRSWEEPER_LOCKS" not in os.environ:
            patch.setenv("AIRSWEEPER_LOCKS", str(tmp_path_factory.mktemp("locks")))
        yield
