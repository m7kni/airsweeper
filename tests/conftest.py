"""Private radio locks and a disposable search server for each test worker."""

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


@pytest.fixture(scope="session")
def postgres_template() -> Iterator[str]:
    if os.getenv("TEST_PARADEDB") != "1":
        pytest.skip("set TEST_PARADEDB=1 with Docker and the search extra")
    from tests.viewer.data import servers

    with servers.paradedb() as (_, dsn):
        yield dsn
