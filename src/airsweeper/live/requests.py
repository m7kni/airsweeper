"""Trace the live service behind ViewerOnly. Never read baggage or trace state."""

from __future__ import annotations

from time import monotonic

from starlette.requests import Request
from starlette.routing import Match, Route
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from airsweeper.viewer.request_telemetry import RequestTelemetry


class LiveRequests(RequestTelemetry):
    """Share request accounting, but accept parents only on known control routes."""

    def __init__(
        self, app: ASGIApp, routes: list[Route], process: dict, signals: tuple, streams: set
    ) -> None:
        # Live routes are unmounted, unlike the viewer API. The common middleware
        # accounts for these like probes, without creating viewer root spans.
        super().__init__(app, (), routes, process, signals)
        self.live_routes = routes
        self.streams = streams
        self.started = self.meter.create_histogram(
            "radio.live.stream.first_byte.duration", unit="s"
        )

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        from opentelemetry.context import Context
        from opentelemetry.trace import SpanKind, StatusCode
        from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

        run = super().__call__
        route = next((r for r in self.live_routes if r.matches(scope)[0] == Match.FULL), None)
        if not route:
            await run(scope, receive, send)
            return
        attrs = {"http.route": route.path_format, "http.request.method": scope["method"]}
        if route.endpoint in self.streams:
            began = monotonic()
            waiting = False

            async def first(message: Message) -> None:
                nonlocal waiting
                await send(message)
                if message["type"] == "http.response.start":
                    waiting = message["status"] == 200 and scope["method"] != "HEAD"
                elif waiting and message["type"] == "http.response.body" and message.get("body"):
                    waiting = False
                    self.started.record(monotonic() - began, attrs)

            await run(scope, receive, first)
            return

        parents = Request(scope).headers.getlist("traceparent")
        parent = Context()
        if len(parents) == 1 and len(parents[0]) == 55:
            parent = TraceContextTextMapPropagator().extract(
                {"traceparent": parents[0]}, context=parent
            )
        with self.tracer.start_as_current_span(
            f"{scope['method']} {route.path_format}",
            context=parent,
            kind=SpanKind.SERVER,
            attributes=attrs,
            links=[self.link],
            record_exception=False,
            set_status_on_exception=False,
        ) as span:

            async def note(message: Message) -> None:
                if message["type"] == "http.response.start":
                    span.set_attribute("http.response.status_code", message["status"])
                    if message["status"] >= 500:
                        span.set_status(StatusCode.ERROR)
                await send(message)

            await run(scope, receive, note)
