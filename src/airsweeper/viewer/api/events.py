"""One database listener per viewer, with a bounded set of hints per browser."""

import asyncio
from collections.abc import AsyncIterator
from contextlib import aclosing

import psycopg
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import Route

from airsweeper.viewer.api import alerts


class Notices:
    """A slow page needs only the newest state, not every intermediate transition."""

    def __init__(self, dsn: str) -> None:
        self.dsn = dsn
        self.pages: dict[asyncio.Event, set[str]] = {}
        self.listener: asyncio.Task | None = None
        self.connected = False
        self.closed = False

    def send(self, kind: str) -> None:
        for wake, pending in self.pages.items():
            pending.add(kind)
            wake.set()

    async def listen(self) -> None:
        try:
            async with await psycopg.AsyncConnection.connect(
                self.dsn, autocommit=True, connect_timeout=5
            ) as conn:
                await conn.execute("LISTEN viewer_change")
                # Read-only viewers have no worker to publish a refresh notice.
                await conn.execute("LISTEN viewer_load")
                self.connected = True
                self.send("ready")
                async with aclosing(conn.notifies()) as notifications:
                    async for notice in notifications:
                        if notice.channel == "viewer_load":
                            self.send("arrival")
                        elif notice.payload in {"arrival", "alert", "job"}:
                            self.send(notice.payload)
        except psycopg.Error:
            # Close the streams. EventSource retries while the browser polls.
            self.send("lost")
        finally:
            self.connected = False

    async def close(self) -> None:
        self.closed = True
        self.send("lost")
        if self.listener:
            self.listener.cancel()
            await asyncio.gather(self.listener, return_exceptions=True)

    async def stream(self, request: Request) -> AsyncIterator[bytes]:
        if self.closed:
            return
        # After a network link changes, Firefox aborts even a healthy loopback
        # stream if it sees no traffic for five seconds. Leave room for jitter.
        heartbeat = 3 if "Firefox/" in request.headers.get("user-agent", "") else 15
        wake = asyncio.Event()
        pending = self.pages[wake] = set()
        if self.listener is None or self.listener.done():
            self.listener = asyncio.create_task(self.listen())
        if self.connected:
            pending.add("ready")
            wake.set()
        try:
            while True:
                try:
                    async with asyncio.timeout(heartbeat):
                        await wake.wait()
                except TimeoutError:
                    yield b": keep alive\n\n"
                    continue
                wake.clear()
                changes = pending.copy()
                pending.clear()
                if "lost" in changes:
                    return
                for kind in sorted(changes):
                    body = b"{}"
                    if kind in {"alert", "ready"}:
                        body = bytes((await alerts.count(request)).body)
                    elif kind == "job":
                        async with request.app.state.db.read() as conn:
                            rows = await conn.execute("""SELECT id::text,state,progress,total
                                FROM viewer.job ORDER BY seq DESC LIMIT 20""")
                            jobs = [
                                {"id": key, "state": state, "progress": progress, "total": total}
                                async for key, state, progress, total in rows
                            ]
                        body = bytes(JSONResponse({"jobs": jobs}).body)
                    yield b"event: " + kind.encode() + b"\ndata: " + body + b"\n\n"
        finally:
            del self.pages[wake]


async def events(request: Request) -> Response:
    """Watch for committed changes. Re-read the current state after reconnecting."""
    if request.method == "HEAD":
        return Response(media_type="text/event-stream")
    return StreamingResponse(
        request.app.state.notices.stream(request),
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
        media_type="text/event-stream",
    )


routes = [Route("/events", events)]
