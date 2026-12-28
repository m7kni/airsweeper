"""Exercise the outbox worker against an invented loopback listener."""

import asyncio
import json
from datetime import timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Thread
from uuid import UUID, uuid4

import pytest

from airsweeper.config import ConfigError
from airsweeper.viewer.alert_delivery import Claim, deliver_one, target


def test_retry_the_frozen_count_until_accepted() -> None:
    received = []
    replies = iter([503, 503, 503, 204])

    class Listener(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            received.append((self.path, body))
            self.send_response(next(replies))
            self.end_headers()

    leases = [Claim(uuid4(), 7, failures) for failures in (0, 1, 10000, 10001)]
    results: list[tuple[UUID, timedelta | None]] = []

    async def claim(destination: bytes) -> Claim:
        assert destination == target(url)
        return leases[len(results)]

    async def finish(token: UUID, delay: timedelta | None) -> None:
        results.append((token, delay))

    with HTTPServer(("127.0.0.1", 0), Listener) as server:
        url = f"http://127.0.0.1:{server.server_port}/digest"
        listener = Thread(target=server.serve_forever, daemon=True)
        listener.start()
        try:
            for _ in leases:
                asyncio.run(deliver_one(claim, finish, url=url))
        finally:
            server.shutdown()
            listener.join(5)
    assert [token for token, _ in results] == [lease.token for lease in leases]
    for (_, delay), (low, high) in zip(
        results[:-1], [(60, 120), (120, 240), (1800, 3600)], strict=True
    ):
        assert delay is not None
        assert low <= delay.total_seconds() <= high
    assert results[-1][1] is None
    assert (
        received
        == [("/digest", {"title": "airsweeper alerts", "count": 7, "link": "/#/alerts"})] * 4
    )


def test_only_claim_for_an_enabled_local_target() -> None:
    destinations = []

    async def claim(destination: bytes) -> None:
        destinations.append(destination)

    async def finish(token: UUID, delay: timedelta | None) -> None:
        pytest.fail("No digest was due")

    asyncio.run(deliver_one(claim, finish))
    with pytest.raises(ConfigError):
        asyncio.run(deliver_one(claim, finish, url="http://outside.example/digest"))
    assert destinations == []
    local = "http://127.0.0.1/digest"
    asyncio.run(deliver_one(claim, finish, url=local))
    assert destinations == [target(local)]
    assert destinations[0] != target(local + "-other")
