"""Check that release moves do not block meaning search reservations."""

import pytest

from airsweeper import listen_embed, listen_search
from airsweeper.harvest import changeover, leases
from tests.viewer.data import servers


def test_embedding_reserves_while_changeover_locked(postgres_template, monkeypatch):
    settings = {
        "model": "example",
        "dimensions": 2,
        "price_per_million": "0.1",
        "tokens_per_day": 100,
        "address": "http://example.invalid",
    }
    # Neither token counting nor the vector request may fetch anything.
    monkeypatch.setattr(listen_embed, "tokens", lambda text, encoding: 3)
    monkeypatch.setattr(listen_embed, "request", lambda settings, texts: [[1, 0]])

    with (
        servers.copy(postgres_template, "changeover_lock") as dsn,
        servers.connect(dsn) as move,
        servers.connect(dsn) as embed,
    ):
        listen_search.initialise(move)
        changeover.lock(move)
        embed.execute("SET lock_timeout='500ms'")

        listen_embed.send(embed, settings, {}, query="a spare battery")

        assert move.execute(
            "SELECT m.name,s.kind,s.tokens FROM radio.embedding_send s "
            "JOIN radio.embedding_model m ON m.id=s.model"
        ).fetchall() == [("example", "Query", 3)]
        with pytest.raises(leases.PlanError, match="another release move is active"):
            changeover.lock(embed)
