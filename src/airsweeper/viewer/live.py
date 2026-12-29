"""Talks to the live service on the radio computer, so that no browser has to.

It speaks HTTP/1.0, where a reply ends when the connection does. That needs no library and suits endless streams.
What comes back is checked: the service is another computer.
"""

from __future__ import annotations

import asyncio
import json
import ssl
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import suppress
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from airsweeper import telemetry
from airsweeper.viewer.errors import Problem

HEADER = "X-Airsweeper-Viewer"  # the service answers nobody else
CONNECT_S = 3.0
REPLY_S = 25.0  # opening a radio takes a while
SILENCE_S = 15.0  # the service says something every few seconds, so this is a lost link
HEAD, BODY = 16_384, 1_000_000
OFF = "The radio computer cannot be reached."


def off(message: str = OFF) -> Problem:
    return Problem("live_off", message, 503, retry=True)


@dataclass(slots=True)
class _Reply:
    status: int
    kind: str
    reader: asyncio.StreamReader
    writer: asyncio.StreamWriter

    def close(self) -> None:
        self.writer.close()


class Live:
    def __init__(self, address: str) -> None:
        self._address = urlsplit(address)

    async def _send(
        self, method: str, path: str, body: bytes = b"", *, control: bool = False
    ) -> _Reply:
        host = self._address.hostname
        if not host:
            raise off("No live radio service is set up.")
        secure = self._address.scheme == "https"
        port = self._address.port or (443 if secure else 80)
        try:
            async with asyncio.timeout(CONNECT_S):
                reader, writer = await asyncio.open_connection(
                    host, port, ssl=ssl.create_default_context() if secure else None, limit=HEAD
                )
        except (OSError, TimeoutError) as error:
            raise off() from error
        try:
            lines = [
                f"{method} {self._address.path.rstrip('/')}/v1{path} HTTP/1.0",
                f"Host: {self._address.netloc.rpartition('@')[2]}",
                f"{HEADER}: 1",
                "Content-Type: application/json",
                f"Content-Length: {len(body)}",
            ]
            if control and telemetry.enabled():
                from opentelemetry.trace.propagation.tracecontext import (
                    TraceContextTextMapPropagator,
                )

                carrier: dict[str, str] = {}
                TraceContextTextMapPropagator().inject(carrier)
                if parent := carrier.get("traceparent"):
                    lines.append(f"traceparent: {parent}")
            writer.write("\r\n".join([*lines, "", ""]).encode("ascii") + body)
            async with asyncio.timeout(REPLY_S):
                await writer.drain()
                head = await reader.readuntil(b"\r\n\r\n")
            first, *rest = head.decode("latin-1").split("\r\n")
            headers = dict(line.lower().split(": ", 1) for line in rest if ": " in line)
            return _Reply(int(first.split(" ")[1]), headers.get("content-type", ""), reader, writer)
        except BaseException as error:
            writer.close()
            broken = (OSError, TimeoutError, ValueError, IndexError, EOFError)
            if isinstance(error, (*broken, asyncio.LimitOverrunError)):
                raise off() from error
            raise

    async def _read(self, reply: _Reply) -> dict[str, Any]:
        """The JSON of a reply. A refusal of the service is passed on in the viewer's own shape."""
        raw = b""
        try:
            async with asyncio.timeout(REPLY_S):
                while piece := await reply.reader.read(65_536):
                    raw += piece
                    if len(raw) > BODY:
                        raise off("The live service gave an answer that makes no sense.")
            found = json.loads(raw)
            if reply.status < 400:
                if not isinstance(found, dict):
                    raise ValueError
                return found
            code, message = found["error"]["code"], found["error"]["message"]
            if not (isinstance(code, str) and isinstance(message, str) and reply.status < 500):
                raise ValueError
        except (OSError, TimeoutError) as error:
            raise off() from error
        except (ValueError, KeyError, TypeError) as error:
            raise off("The live service gave an answer that makes no sense.") from error
        finally:
            reply.close()
        raise Problem(code, message, reply.status)

    async def ask(self, method: str, path: str, body: Any = None) -> dict[str, Any]:
        reply = await self._send(
            method, path, b"" if body is None else json.dumps(body).encode(), control=True
        )
        return await self._read(reply)

    async def frames(self, path: str) -> AsyncGenerator[bytes]:
        """Read bounded length-prefixed frames from the configured service."""
        reply = await self._send("GET", path)
        try:
            if reply.status != 200 or reply.kind != "application/octet-stream":
                raise off()
            while True:
                async with asyncio.timeout(SILENCE_S):
                    size = int.from_bytes(await reply.reader.readexactly(4), "little")
                    if not 0 < size <= 32792:
                        raise off()
                    frame = await reply.reader.readexactly(size)
                yield frame
        except (OSError, TimeoutError, EOFError) as error:
            raise off() from error
        finally:
            reply.close()

    async def stream(self, path: str, kind: str) -> AsyncIterator[bytes]:
        """Open a stream. It ends when the service ends it, and when the link is lost."""
        reply = await self._send("GET", path)
        if reply.status != 200 or not reply.kind.startswith(kind):
            await self._read(reply)
            raise off("The live service gave an answer that makes no sense.")
        return self._pieces(reply)

    async def _pieces(self, reply: _Reply) -> AsyncIterator[bytes]:
        first = telemetry.enabled()
        try:
            with suppress(OSError, TimeoutError):
                while True:
                    async with asyncio.timeout(SILENCE_S):
                        piece = await reply.reader.read(65_536)
                    if not piece:
                        return
                    if first:
                        from opentelemetry.trace import get_current_span

                        get_current_span().add_event("radio.live.stream.first_byte")
                        first = False
                    yield piece
        finally:
            reply.close()
