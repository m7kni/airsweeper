"""Each expensive route family shares one allowance across its resource identifiers."""

import asyncio
from pathlib import Path

import httpx
import pytest
from starlette.responses import Response

from airsweeper.config import ConfigError
from airsweeper.viewer import access
from tests.viewer.test_app import settings


@pytest.mark.parametrize("entry", ["audio = 0", "live = true", "unknown = 3", "alerts = -1"])
def test_invalid_group_or_limit(tmp_path: Path, entry: str):
    with pytest.raises(ConfigError, match="rate_limits"):
        settings(tmp_path, "[viewer.rate_limits]\n" + entry)


@pytest.mark.parametrize(
    ("group", "first", "next_request"),
    [
        ("pictures", "pictures", "pictures/example/item/image"),
        ("redecode", "redecode/example/item", "redecode/example/another/listen"),
        ("redecode", "redecode/example/item", "recordings/another/read-clip"),
        ("audio", "items/example/audio", "items/another/conversation/audio"),
        (
            "audio",
            "items/example/audio",
            "listening/00000000-0000-4000-8000-000000000000/benchmark",
        ),
        ("rules", "rules/preview", "rules/preview"),
        ("alerts", "alerts/preview", "alerts/preview"),
        ("meaning", "meaning/query", "meaning/query"),
        ("live", "live/radios/example/sound", "live/radios/another/events"),
        (
            "audio",
            "items/example/audio",
            "listening/00000000-0000-4000-8000-000000000000/1/audio/2",
        ),
    ],
)
def test_allowance(monkeypatch: pytest.MonkeyPatch, group: str, first: str, next_request: str):
    async def exercise():
        now = 10.0
        monkeypatch.setattr(access, "monotonic", lambda: now)
        app = access.Access(Response(status_code=204), policy=None, limits={group: 1})
        method = "POST" if group in {"rules", "alerts", "meaning", "redecode"} else "GET"
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://localhost/api/v1/"
        ) as client:
            assert (await client.request(method, first)).status_code == 204
            now += 14.5
            reply = await client.request(method, next_request)
            assert reply.status_code == 429
            assert reply.headers["Retry-After"] == "46"
            now += 45.5
            assert (await client.request(method, next_request)).status_code == 204

    asyncio.run(exercise())
