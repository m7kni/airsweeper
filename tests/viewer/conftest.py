"""The invented evening for tests that only read. Tests that change data start their own database."""

from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path

import pytest

from tests.viewer import data
from tests.viewer.contract import check_api
from tests.viewer.data import servers

__all__ = ["check_api"]


@pytest.fixture(scope="session")
def evening(tmp_path_factory: pytest.TempPathFactory) -> Iterator[str]:
    """The connection string of a user that can only read the filled database."""
    if os.getenv("TEST_PARADEDB") != "1":
        pytest.skip("set TEST_PARADEDB=1 with Docker and the search extra")
    folder: Path = tmp_path_factory.mktemp("evening")
    folder.chmod(0o700)
    with servers.paradedb() as (_, dsn):
        with servers.connect(dsn) as pg:
            data.fill(pg, folder)
            reader = servers.reader(pg, dsn)
        yield reader
