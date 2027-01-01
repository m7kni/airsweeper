"""The server: who may ask, what a write must carry, and when to stop work."""

from __future__ import annotations

import asyncio
import logging
import os
from collections.abc import AsyncGenerator, Callable
from contextlib import ExitStack, asynccontextmanager, suppress
from dataclasses import replace
from io import BytesIO
from pathlib import Path
from socket import socket
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING, Any

import psycopg
import uvicorn
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from airsweeper import __version__, diagnostics
from airsweeper.config import ConfigError, Viewer
from airsweeper.listen_search import private
from airsweeper.packs import BandPlan
from airsweeper.viewer import api, mcp_http, mcp_services, migrate, openapi, paging, worker
from airsweeper.viewer.access import Access
from airsweeper.viewer.api.events import Notices
from airsweeper.viewer.api.health import healthz, readyz, upgrade_problem
from airsweeper.viewer.db import Database
from airsweeper.viewer.errors import HANDLERS, Problem
from airsweeper.viewer.files import Files
from airsweeper.viewer.query.parse import REFERENCE_PLAN
from airsweeper.viewer.request_telemetry import RequestTelemetry, observe_problem
from airsweeper.viewer.settings import Settings, collector_origin, resolve
from airsweeper.web.app import Guard, authority

if TYPE_CHECKING:
    from opentelemetry.metrics import Meter

_READS = ("GET", "HEAD")
_MAX_BODY = 2 * 1024 * 1024
_FOREIGN_HOST = Problem(
    "host_not_allowed", "This host name is not allowed. Add it to hosts under [viewer].", 403
)


def _matches_host(origin: str, host: str) -> bool:
    # The public scheme can differ from the connection behind a proxy.
    scheme, _, source = origin.partition("://")
    port = {"http": 80, "https": 443}.get(scheme.lower())
    if port is None:
        return False
    target = authority(host, port)
    return target is not None and authority(source, port) == target


class WriteCheck:
    """Require the viewer's own origin for writes, even from authenticated owners."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and scope["path"] == "/mcp":
            if not scope["app"].state.settings.mcp_enabled:
                missing = Problem("not_found", "There is nothing at this address.", 404)
                await missing.reply()(scope, receive, send)
                return
            # This read transport validates its own Host, optional Origin, JSON and body size.
            await self.app(scope, receive, send)
            return
        if scope["type"] == "http" and scope["method"] not in _READS:
            headers = Request(scope).headers
            origins = headers.getlist("origin")
            problem = None
            if len(origins) != 1 or not _matches_host(origins[0], headers.get("host", "")):
                problem = Problem("foreign_origin", "A change must come from the viewer.", 403)
            elif (
                headers.get("content-type", "").split(";")[0].strip().lower() != "application/json"
            ):
                problem = Problem("not_json", "A change must be sent as JSON.", 415)
            if problem:
                await problem.reply()(scope, receive, send)
                return
            await self._write(scope, receive, send)
            return
        await self.app(scope, receive, send)

    async def _write(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Check the whole write before acting, even for commands that take no arguments."""
        body = BytesIO()
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            piece = message.get("body", b"")
            if body.tell() + len(piece) > _MAX_BODY:
                problem = Problem("too_large", "Send at most 2 MiB in one request.", 413)
                await problem.reply()(scope, receive, send)
                return
            body.write(piece)
            if not message.get("more_body"):
                break

        sent = False

        async def replay() -> Message:
            nonlocal sent
            if sent:
                return await receive()
            sent = True
            return {"type": "http.request", "body": body.getvalue()}

        await self.app(scope, replay, send)


class UpgradeGate:
    """Do not rely on a proxy polling readiness before forwarding traffic."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if (
            scope["type"] == "http"
            and scope["path"] not in ("/healthz", "/readyz")
            and (problem := upgrade_problem(Request(scope)))
        ):
            await problem.reply()(scope, receive, send)
            return
        await self.app(scope, receive, send)


class SchemaGate:
    """Keep diagnostics reachable, but do not run API handlers against known drift."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and scope["path"] != f"{api.PREFIX}/health":
            db: Database = scope["app"].state.db
            if db.incompatible:
                await db.check()
        await self.app(scope, receive, send)


class StopWhenDropped:
    """Cancels a read when the browser goes away before the reply starts, and its query with it.

    A write runs to its end. Once a reply has started, the reply itself watches the connection.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["method"] not in _READS:
            await self.app(scope, receive, send)
            return
        started = False

        async def dropped() -> None:
            while (await receive())["type"] != "http.disconnect":
                pass

        async def note(message: Any) -> None:
            nonlocal started
            started = True
            watch.cancel()
            await send(message)

        watch = asyncio.create_task(dropped())
        work = asyncio.ensure_future(self.app(scope, receive, note))
        try:
            await asyncio.wait((watch, work), return_when=asyncio.FIRST_COMPLETED)
            if started or work.done():
                await work
        finally:
            watch.cancel()
            work.cancel()
            await asyncio.gather(watch, work, return_exceptions=True)


class _PagingKey:
    """Keep concurrently served viewers' page and follow markers separate."""

    def __init__(self, app: ASGIApp, key: bytes) -> None:
        self.app = app
        self.key = key

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        with paging._KEY.set(self.key):
            await self.app(scope, receive, send)


class _SearchReference:
    """Use the same reference plan for every API filter as the viewer's band list."""

    def __init__(self, app: ASGIApp, plan: BandPlan) -> None:
        self.app = app
        self.plan = plan

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        with REFERENCE_PLAN.set(self.plan):
            await self.app(scope, receive, send)


class _Assets(StaticFiles):
    async def get_response(self, path: str, scope: Scope) -> Response:
        response = await super().get_response(path, scope)
        if "etag" in response.headers:
            response.headers["cache-control"] = "private, no-cache"
        return response


async def _upgrade(
    settings: Settings, meter: Meter | None, db: Database, start_worker: Callable[[], None] | None
) -> bool:
    """Keep owner credentials out of the service pools, worker and diagnostics."""
    assert settings.upgrade is not None
    path, volume = settings.upgrade
    log = logging.getLogger("uvicorn.error")
    events = meter.create_counter("airsweeper.viewer.upgrade") if meter else None

    def report(stage: str) -> None:
        log.warning("database upgrade: %s", stage)
        if events:
            events.add(1, {"stage": stage})

    report("waiting")
    try:
        dsn = await asyncio.to_thread(private, path)
        if not dsn:
            raise ValueError("empty upgrade connection")
        async with await psycopg.AsyncConnection.connect(dsn, connect_timeout=5) as owner:
            changed = await migrate.upgrade(owner, settings, volume)
        # After commit, check the actual limited pools before opening either gate.
        await db.check()
        if start_worker:
            start_worker()
    except (OSError, ValueError, psycopg.Error, Problem) as error:
        report("failed")
        if isinstance(error, migrate.UntrackedCopy):
            log.error(
                "no verified search history: follow the separate import in the viewer deployment "
                "guide; use a new database and reload saved results or recordings"
            )
        elif isinstance(error, migrate.ChecksumMismatch):
            log.error("migration checksum mismatch")
        elif isinstance(error, migrate.UnknownMigration):
            log.error("unknown migration")
        elif isinstance(error, migrate.ManualUpgradeRequired):
            log.error("manual upgrade required")
        else:
            log.error("check upgrade settings, disk and migration history")
        return False
    report("applied" if changed else "current")
    return True


def create_app(
    settings: Settings,
    *,
    notices: Notices | None = None,
    start_worker: Callable[[], None] | None = None,
    mcp_can_read: Callable[[Request], bool] | None = None,
) -> ASGIApp:
    """Handlers find the pools at request.app.state.db and the settings at .settings."""

    process = diagnostics.token()
    signals = None
    if process:
        from airsweeper.telemetry import request_signals

        # The process owns the providers, including their shutdown and flush.
        signals = request_signals("airsweeper.viewer")
    api_routes = api.discover()
    probes = [Route("/healthz", healthz), Route("/readyz", readyz)]

    @asynccontextmanager
    async def lifespan(app: Starlette) -> AsyncGenerator[None]:
        app.state.settings = settings
        app.state.meaning_pages = {}
        app.state.meaning_scans = {}
        app.state.notices = notices or Notices(settings.read_dsn)
        app.state.db = Database(
            settings.read_dsn, settings.edit_dsn, meter=signals[1] if signals else None
        )
        await app.state.db.open()
        app.state.files = Files(settings, app.state.db)
        upgrade = (
            asyncio.create_task(
                _upgrade(settings, signals[1] if signals else None, app.state.db, start_worker)
            )
            if settings.upgrade
            else None
        )
        app.state.upgrade = upgrade
        try:
            if upgrade is None:
                await app.state.db.start_serving()
            with TemporaryDirectory() as folder:
                app.state.openapi = openapi.write(folder, native)
                yield
        finally:
            if upgrade is not None:
                upgrade.cancel()
                with suppress(asyncio.CancelledError):
                    await upgrade
            await app.state.notices.close()
            await app.state.files.close()
            await app.state.db.close()

    faro = settings.faro
    origin = collector_origin(faro)

    async def client(request: Request) -> JSONResponse:
        # Explicit public fields only. Never serialise the viewer settings.
        if not origin:
            return JSONResponse(None)
        return JSONResponse(
            {
                "version": __version__,
                "url": faro.url,
                "name": faro.name,
                "environment": faro.environment,
                "samplingRate": faro.sampling_rate,
                "tracing": faro.tracing,
                "replay": faro.replay,
                "replaySamplingRate": faro.replay_sampling_rate,
                "fullText": faro.full_text,
            }
        )

    native = [
        *probes,
        Route("/client.json", client),
        Mount(
            api.PREFIX,
            routes=api_routes,
            middleware=[
                Middleware(SchemaGate),
                Middleware(_SearchReference, plan=settings.reference_plan),
            ],
        ),
    ]
    middleware = [Middleware(WriteCheck), Middleware(StopWhenDropped)]
    if settings.upgrade:
        middleware.append(Middleware(UpgradeGate))
    if settings.paging_key is not None:
        middleware.insert(0, Middleware(_PagingKey, key=settings.paging_key))
    if settings.auth or settings.rate_limits or settings.live_streams:
        middleware.insert(
            0,
            Middleware(
                Access,
                policy=settings.auth,
                limits=settings.rate_limits,
                mcp_enabled=settings.mcp_enabled,
                live_streams=settings.live_streams,
            ),
        )
    app = Starlette(
        routes=[
            *native,
            *mcp_http.routes(
                lambda tool, args: mcp_services.load(app, tool, args),
                enabled=settings.mcp_enabled,
                can_read=mcp_can_read,
            ),
            Mount("/", _Assets(directory=Path(__file__).parent / "static", html=True)),
        ],
        middleware=middleware,
        exception_handlers={cls: observe_problem(handler) for cls, handler in HANDLERS.items()}
        if signals
        else HANDLERS,
        lifespan=lifespan,
    )
    # Outside Starlette so that its error replies carry the security headers too.
    guard = Guard(
        app, settings.hosts, refused=_FOREIGN_HOST.body, loopback_only=True, collector_origin=origin
    )
    # Only the viewer shares one local audio response between playback and the waveform.
    guard.headers["content-security-policy"] += "; media-src 'self' blob:"
    return (
        RequestTelemetry(guard, api_routes, probes, process, signals)
        if signals and process
        else guard
    )


def serve(viewer: Viewer, base: Path) -> None:
    settings = resolve(viewer, base, auth_supported=True)
    listen = os.environ.get("AIRSWEEPER_LISTEN") or settings.listen
    if settings.live_streams and listen not in ("127.0.0.1", "::1", "localhost"):
        raise ConfigError("viewer.live_streams needs a loopback listener")
    shown = "127.0.0.1" if listen in ("0.0.0.0", "::") else listen
    print(f"the viewer is at http://{shown}:{settings.port}/", flush=True)
    notices = Notices(settings.read_dsn)

    class Server(uvicorn.Server):
        async def shutdown(self, sockets: list[socket] | None = None) -> None:
            # Lifespan shutdown comes *after* the last request. End the open
            # event streams first without imposing a deadline on ordinary writes.
            await notices.close()
            await super().shutdown(sockets)

    with ExitStack() as services:

        def start_worker() -> None:
            services.enter_context(worker.beside(replace(settings, auth=None, upgrade=None)))

        if not settings.upgrade:
            start_worker()
        config = uvicorn.Config(
            create_app(settings, notices=notices, start_worker=start_worker),
            host=listen,
            port=settings.port,
            log_level="warning",
            access_log=False,
            # Access needs the socket peer, not a forwarded address.
            proxy_headers=not (
                settings.auth
                or settings.rate_limits
                or settings.mcp_enabled
                or settings.live_streams
            ),
            server_header=False,
        )
        Server(config).run()
