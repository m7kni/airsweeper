"""Local model settings and an invented loopback service."""

import json

import pytest

from airsweeper import listen_embed
from tests.viewer.data.embeddings import gateway

LOCAL = {
    "address": "http://127.0.0.1/v1",
    "model": "example/local:small",
    "dimensions": 512,
    "price_per_million": 0,
    "tokens_per_day": 1000,
    "viewer": True,
}


@pytest.mark.parametrize("dimensions", [512, 768, 1024])
def test_local_request(tmp_path, dimensions):
    with gateway(
        tmp_path, model="example/local:small", dimensions=dimensions, price="0"
    ) as received:
        settings = json.loads((tmp_path / "embedding.json").read_bytes())
        assert listen_embed.validate(settings) == 0
        assert listen_embed.request(settings, ["car"]) == [[1] + [0] * (dimensions - 1)]
        assert received == ["car"]
        assert listen_embed.gateway(settings) != listen_embed.gateway(settings | {"model": "other"})


@pytest.mark.parametrize(
    "change",
    [
        {"address": "https://example.org/v1"},
        {"address": "http://192.0.2.1/v1", "viewer": False},
        {"address": "http://127.0.0.1@example.org/v1"},
        {"price_per_million": -1},
        {"model": ""},
        {"dimensions": 513},
        {"headers": {"Example": "value"}},
        {"encoding": "cl100k_base"},
    ],
)
def test_invalid_local_settings(change):
    with pytest.raises(ValueError):
        listen_embed.validate(LOCAL | change)
