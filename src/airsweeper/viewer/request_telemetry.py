"""Opt-in HTTP telemetry. Only route templates and fixed outcome labels leave the viewer."""

from __future__ import annotations

import asyncio
import json
from collections import defaultdict
from collections.abc import Awaitable, Callable, Sequence
from time import monotonic_ns, time_ns
from typing import TYPE_CHECKING

from starlette._utils import get_route_path
from starlette.requests import ClientDisconnect, Request
from starlette.responses import JSONResponse
from starlette.routing import BaseRoute, Route
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from airsweeper.viewer.api import PREFIX

if TYPE_CHECKING:
    from opentelemetry.logs import Logger
    from opentelemetry.metrics import Meter
    from opentelemetry.trace import Tracer

_SCOPE = "airsweeper.viewer.observed"
_NS_PER_SECOND = 1_000_000_000
_METHODS = {"CONNECT", "DELETE", "GET", "HEAD", "OPTIONS", "PATCH", "POST", "PUT", "QUERY", "TRACE"}
_SECONDS = (0.005, 0.01, 0.025, 0.05, 0.075, 0.1, 0.25, 0.5, 0.75, 1, 2.5, 5, 7.5, 10)
# Problem codes are part of the API, not arbitrary labels. A new 5xx code defaults
# to its HTTP status until explicitly added here. Never use the message.
_ERRORS = {
    "audio_busy",
    "bad_format",
    "cleaning_busy",
    "cleaning_failed",
    "copies_not_private",
    "database_error",
    "database_unavailable",
    "exports_busy",
    "exports_offline",
    "file_unreadable",
    "internal",
    "live_busy",
    "live_off",
    "no_copy",
    "no_coverage",
    "no_folder",
    "no_item",
    "not_migrated",
    "overlay_busy",
    "refused",
    "signal_busy",
    "signal_unsure",
    "sound_failed",
    "storage_busy",
    "storage_missing",
    "storage_offline",
    "too_busy",
    "too_slow",
    "unavailable",
    "wrong_schema",
}


def observe_problem(
    handler: Callable[[Request, Exception], Awaitable[JSONResponse]],
) -> Callable[[Request, Exception], Awaitable[JSONResponse]]:
    """Read only the code of the viewer's own exception reply, not the ASGI body stream."""

    async def observed(request: Request, error: Exception) -> JSONResponse:
        reply = await handler(request, error)
        if reply.status_code >= 500 and _SCOPE in request.scope:
            code = json.loads(bytes(reply.body))["error"]["code"]
            if isinstance(code, str) and code in _ERRORS:
                request.scope[_SCOPE] = code
        return reply

    return observed


class RequestTelemetry:
    """Observe HTTP outside the host guard and Starlette's error middleware."""

    def __init__(
        self,
        app: ASGIApp,
        api_routes: Sequence[BaseRoute],
        probes: Sequence[Route],
        process: dict,
        signals: tuple[Tracer, Meter, Logger],
    ) -> None:
        from opentelemetry.trace import Link, SpanContext, TraceFlags

        self.app = app
        self.tracer, self.meter, self.logger = signals
        self.link = Link(
            SpanContext(
                int(process["traceId"], 16),
                int(process["spanId"], 16),
                is_remote=False,
                trace_flags=TraceFlags(process["traceFlags"]),
            )
        )
        self.duration = self.meter.create_histogram(
            "http.server.request.duration", unit="s", explicit_bucket_boundaries_advisory=_SECONDS
        )
        self.active = self.meter.create_up_down_counter(
            "http.server.active_requests", unit="{request}"
        )
        self.first_byte = self.meter.create_histogram(
            "radio.viewer.response.first_byte.duration",
            unit="s",
            explicit_bucket_boundaries_advisory=_SECONDS,
        )
        self.stream = self.meter.create_histogram(
            "radio.viewer.response.stream.duration",
            unit="s",
            explicit_bucket_boundaries_advisory=_SECONDS,
        )
        self.routes: dict[int, list[tuple[str, Route]]] = defaultdict(list)
        for prefix, routes in (("", probes), (PREFIX, api_routes)):
            for route in routes:
                if isinstance(route, Route):
                    self.routes[id(route.endpoint)].append((prefix, route))

    def _route(self, scope: Scope) -> str | None:
        # Starlette supplies the endpoint (including when answering 405). Most
        # endpoints own one route. For aliases, resolve just those templates.
        routes = self.routes.get(id(scope.get("endpoint")))
        if not routes:
            return None
        if len(routes) == 1:
            prefix, route = routes[0]
            return prefix + route.path_format
        partial = None
        path = get_route_path(scope)
        for prefix, route in routes:
            if route.path_regex.fullmatch(path):
                template = prefix + route.path_format
                if not route.methods or scope["method"] in route.methods:
                    return template
                partial = partial or template
        return partial

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        from opentelemetry.context import Context
        from opentelemetry.trace import SpanKind, use_span

        began = monotonic_ns()
        stamp = time_ns()
        path = get_route_path(scope)
        api = path == PREFIX or path.startswith(PREFIX + "/")
        kind = "api" if api else "probe" if path in ("/healthz", "/readyz") else "static"
        method = scope["method"] if scope["method"] in _METHODS else "_OTHER"
        name = method if method != "_OTHER" else "HTTP"
        active = {"http.request.method": method}
        if (scheme := scope.get("scheme", "http")) in ("http", "https"):
            active["url.scheme"] = scheme
        self.active.add(1, active)
        attrs: dict[str, str | int | bool] = {**active, "radio.viewer.request.kind": kind}
        span = (
            self.tracer.start_span(
                name, context=Context(), kind=SpanKind.SERVER, links=[self.link], start_time=stamp
            )
            if api
            else None
        )
        status = None
        first = end = None
        streaming = dropped = False
        scope[_SCOPE] = None
        unexpected = None

        async def watch() -> Message:
            nonlocal dropped
            message = await receive()
            if message["type"] == "http.disconnect" and end is None:
                dropped = True
            return message

        async def note(message: Message) -> None:
            nonlocal status, first, end, streaming
            await send(message)
            if message["type"] == "http.response.start":
                status = message["status"]
            elif message["type"] == "http.response.body":
                if first is None and method != "HEAD" and message.get("body"):
                    first = monotonic_ns()
                if message.get("more_body"):
                    streaming = True
                else:
                    end = monotonic_ns()
            elif message["type"] == "http.response.pathsend":
                end = monotonic_ns()

        try:
            if span is None:
                await self.app(scope, watch, note)
            else:
                with use_span(span, record_exception=False, set_status_on_exception=False):
                    await self.app(scope, watch, note)
        except ClientDisconnect, asyncio.CancelledError:
            dropped = True
            raise
        except Exception as error:
            unexpected = error
            raise
        finally:
            finished = end if end is not None else monotonic_ns()
            elapsed_ns = finished - began
            if (route := self._route(scope)) is not None:
                attrs["http.route"] = route
            if status is not None:
                attrs["http.response.status_code"] = status
            if unexpected is not None or (status is not None and status >= 500):
                attrs["error.type"] = scope[_SCOPE] or (
                    "internal" if unexpected is not None else str(status)
                )
            elif dropped:
                attrs["radio.viewer.cancelled"] = True
            self.active.add(-1, active)
            self.duration.record(elapsed_ns / _NS_PER_SECOND, attrs)
            if first is not None:
                self.first_byte.record((first - began) / _NS_PER_SECOND, attrs)
                if streaming:
                    self.stream.record((finished - first) / _NS_PER_SECOND, attrs)
            if span is not None:
                if route is not None:
                    span.update_name(f"{name} {route}")
                span.set_attributes(attrs)
                end_stamp = stamp + elapsed_ns
                try:
                    self._finish(span, end_stamp, attrs, unexpected)
                finally:
                    span.end(end_time=end_stamp)

    def _finish(self, span, stamp: int, attrs, unexpected: Exception | None) -> None:
        from opentelemetry.context import Context
        from opentelemetry.logs import SeverityNumber
        from opentelemetry.trace import StatusCode, set_span_in_context

        if "error.type" in attrs:
            span.set_status(StatusCode.ERROR)
        if unexpected is not None:
            from airsweeper.telemetry import _failure

            self.logger.emit(
                timestamp=stamp,
                context=set_span_in_context(span, Context()),
                severity_number=SeverityNumber.ERROR,
                severity_text="ERROR",
                body="failure",
                event_name="radio.viewer.request.failure",
                attributes={**attrs, **_failure(unexpected)},
            )
