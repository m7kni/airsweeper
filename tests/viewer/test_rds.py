"""Checked RDS service details through the private search copy and HTTP API."""

import json
import os
from urllib.parse import urlencode
from urllib.request import urlopen

import pytest

from airsweeper import cli, listen_search
from airsweeper.viewer import migrate
from tests.test_rds_command import _source, export, harvest
from tests.viewer.data import servers


@pytest.mark.parametrize("mode", ["listen", "harvest"])
def test_rds_details(tmp_path, monkeypatch, mode):
    if os.getenv("TEST_PARADEDB") != "1":
        pytest.skip("set TEST_PARADEDB=1 with Docker and the search extra")
    source = _source(tmp_path, monkeypatch)
    if mode == "listen":
        assert cli.main(export(tmp_path, source)) == 0
        path = tmp_path / "listen.db"
    else:
        path = harvest(tmp_path, source, "metadata-rds", "observe")
    with servers.paradedb() as (_, dsn), servers.connect(dsn) as pg:
        listen_search.initialise(pg)
        listen_search.sync(pg, path)
        reader = servers.reader(pg, dsn)
        with pg.transaction():
            for group in migrate.SCHEMAS:
                migrate.apply(pg, group)
            migrate._let_read(pg, servers.READER)
        with servers.viewer(tmp_path, reader) as url:

            def get(route, **params):
                with urlopen(
                    url + "api/v1/" + route + "?" + urlencode(params), timeout=10
                ) as reply:
                    return json.load(reply)

            criteria = json.dumps({"types": ["rds"], "routine": True})
            results = get("search", filter=criteria)["items"]
            # The declared passband is not a second checked reception.
            expected = ["none", "passed"] if mode == "harvest" else ["passed"]
            assert sorted(row["checked"] for row in results) == expected
            (item,) = [row for row in results if row["checked"] == "passed"]
            assert item.get("text") is None
            detail = get("items/" + item["key"], recording=item["recording"])
            names = {part["name"] for part in detail["fields"]}
            assert {"pi", "pty", "af_khz", "blocks"} <= names
            assert "text" not in names and not detail["texts"]
            if mode == "harvest":
                assert {"station", "radiotext"} <= names
                assert any(party["scheme"] == "rds-pi" for party in detail["identities"])
            else:
                assert "station" in names
                assert "radiotext" not in names
