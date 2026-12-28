"""The viewer accepts only the owner's keyless embedding settings."""

import asyncio
import json
from dataclasses import replace

import pytest

from airsweeper import cli
from airsweeper.config import ConfigError
from airsweeper.viewer import embedding
from airsweeper.viewer.errors import Problem
from airsweeper.viewer.query import Filter, match
from tests.viewer.data.embeddings import allow, gateway
from tests.viewer.test_app import settings
from tests.viewer.test_meaning import MESSAGE, OPTIONS, SPEECH, world

__all__ = ["world"]


def test_embedding_settings(tmp_path):
    assert not settings(tmp_path).embedding
    key = "embedding_file = 'embedding.json'"
    with gateway(tmp_path) as received:
        path = tmp_path / "embedding.json"
        good = json.loads(path.read_bytes())
        assert settings(tmp_path, key).embedding == good
        for bad in [
            {"address": "http://@localhost"},
            {"headers": {"Example": "private"}},
            {"viewer": False},
            {"model": "other"},
            {"dimensions": 1},
            {"price_per_million": 0},
            {"tokens_per_day": 0},
        ]:
            path.write_text(json.dumps(good | bad))
            with pytest.raises(ConfigError, match="embedding_file"):
                settings(tmp_path, key)
        assert not received


def test_listener_and_viewer_share_allowance(world):
    pg, folder = world.pg, world.folder
    allow(pg)
    with gateway(folder) as received:
        path = folder / "embedding.json"
        config = replace(world.settings, embedding=json.loads(path.read_bytes()))
        cmd = ["listen", "embed", "--dsn-file", str(folder / "edit.dsn"), "--settings", str(path)]
        assert cli.main([*cmd, "--execute"]) != 0 and not received
        world.run(lambda conn: embedding.configure(conn, config, OPTIONS | {"speech": True}))
        assert cli.main(cmd) == 0 and not received
        assert cli.main([*cmd, "--execute"]) == 0
        assert sorted(received) == sorted([MESSAGE, SPEECH])
        report = lambda: world.run(lambda conn: embedding.settings(conn, config))
        before = report()
        assert before["spent"] == 10 and before["dollars"] == 0.0000013
        assert asyncio.run(embedding.send(config, before, {}, MESSAGE))[1]
        assert report() == before and len(received) == 2
        # Only one more token fits across all days.
        pg.execute("INSERT INTO radio.budget VALUES(current_date-1,1,9.99999857)")
        assert asyncio.run(embedding.send(config, before, {}, "car"))[1]
        assert report()["left"] == 0 and received[-1] == "car"

        async def find(conn, live=False):
            vector = await embedding.cached(conn, "car")
            assert vector is not None
            found = await match.compile(conn, Filter())
            return await embedding.ranked(conn, before, found, vector, live=live)

        items, partial, last = world.run(find)
        assert last is None
        assert [item["passage"] for item in items] == [MESSAGE] and not partial
        pg.execute("DELETE FROM viewer_derived.coverage_passage")
        assert world.run(lambda conn: find(conn, live=True)) == (items, partial, last)
        with pytest.raises(Problem, match="budget"):
            asyncio.run(embedding.send(config, before, {}, "fire"))
        assert len(received) == 3
        world.run(lambda conn: embedding.configure(conn, config, OPTIONS | {"enabled": False}))
        assert cli.main([*cmd, "--execute"]) != 0
        with pytest.raises(Problem, match="off"):
            asyncio.run(embedding.send(config, before, {}, "car"))
