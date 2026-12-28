"""Opt-in service measurements. Pass only fixed roles, counts and response status."""

from __future__ import annotations

import os
import re
import time
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass
from http.client import HTTPException
from threading import Lock, Thread
from typing import TYPE_CHECKING

from airsweeper import diagnostics, telemetry

if TYPE_CHECKING:
    from opentelemetry.sdk.metrics import MeterProvider
    from opentelemetry.trace import Span

_SDK_ERRORS = (ImportError, AttributeError, OSError, RuntimeError, TypeError, ValueError)
_OUTCOMES = frozenset(
    {
        "transcribed",
        "no_speech",
        "speech_not_understood",
        "uncertain",
        "empty",
        "deferred",
        "timeout",
        "invalid_audio",
        "missing_audio",
        "unreadable_audio",
        "http_error",
        "invalid_response",
        "http_1xx",
        "http_2xx",
        "http_3xx",
        "http_4xx",
        "http_5xx",
    }
)
_BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.075, 0.1, 0.25, 0.5, 0.75, 1, 2.5, 5, 7.5, 10)
_STARTUP_LIMIT = 2.5  # Match the job dispatcher's cold shutdown allowance.
_STARTUP_SPANS = 64


class _Meters:
    def __init__(self, meter):
        from opentelemetry.semconv.metrics.http_metrics import HTTP_CLIENT_REQUEST_DURATION

        self.duration = meter.create_histogram(
            HTTP_CLIENT_REQUEST_DURATION, unit="s", explicit_bucket_boundaries_advisory=_BUCKETS
        )
        self.transcripts = meter.create_counter("radio.transcript.outcomes", unit="{call}")
        self.tokens = meter.create_counter("radio.embedding.tokens.sent", unit="{token}")
        self.share = meter.create_gauge("radio.embedding.budget.used", unit="1")


class _Scope:
    def __init__(self, *, metrics: bool, traces: bool):
        self.metrics = metrics
        self.traces = traces
        self.provider: MeterProvider | None = None
        self.instruments: _Meters | None = None
        self.started = False
        self.lock = Lock()
        self.startup: Thread | None = None
        self.pending: list[tuple[Span, int]] = []

    def end(self, owner: telemetry._Run, span: Span, stamp: int) -> None:
        if not owner.ready and not owner.closed:
            with self.lock:
                if not owner.ready and not owner.closed:
                    if len(self.pending) < _STARTUP_SPANS:
                        # Unlike job spans, a CLIENT span can finish before the
                        # dispatcher attaches its processor. Keep the request
                        # end time and never wait for it on the request thread.
                        self.pending.append((span, stamp))
                        if self.startup is None:
                            self.startup = Thread(
                                target=self._drain,
                                args=(owner,),
                                name="radio-service-spans",
                                daemon=True,
                            )
                            self.startup.start()
                        return
                    owner.lost += 1
        span.end(end_time=stamp)

    def _drain(self, owner: telemetry._Run) -> None:
        deadline = time.monotonic() + _STARTUP_LIMIT
        while not owner.ready and not owner.closed and time.monotonic() < deadline:
            time.sleep(0.01)
        with self.lock:
            if not owner.ready:
                owner.lost += len(self.pending)
            for span, stamp in self.pending:
                with suppress(*_SDK_ERRORS):
                    span.end(end_time=stamp)
            self.pending.clear()
            self.startup = None

    def flush_traces(self) -> None:
        with self.lock:
            startup = self.startup
        if startup is not None:
            startup.join(timeout=_STARTUP_LIMIT)

    def meters(self):
        owner = _owner()
        if owner is None or not self.metrics:
            return None
        # The command can enter the scope before telemetry starts. Initialise
        # on first use and share instruments across viewer request threads.
        with self.lock:
            if not self.started:
                self.started = True
                with suppress(*_SDK_ERRORS):
                    self._start(owner.tp.resource)
            return self.instruments

    def _start(self, resource):
        from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
        from opentelemetry.metrics import NoOpMeterProvider
        from opentelemetry.sdk.metrics import MeterProvider
        from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader

        # The job meter provider is private to its dispatcher. Use the same
        # resource and timeout rules, without exporting SDK internal metrics.
        exporter = OTLPMetricExporter(
            timeout=telemetry._export_timeout("metrics"), meter_provider=NoOpMeterProvider()
        )
        reader = PeriodicExportingMetricReader(
            exporter, export_interval_millis=10000, export_timeout_millis=400
        )
        self.provider = MeterProvider(
            resource=resource, metric_readers=[reader], shutdown_on_exit=False
        )
        self.instruments = _Meters(self.provider.get_meter("airsweeper.listen.services"))


_scope: ContextVar[_Scope | None] = ContextVar("listen_service_scope", default=None)
_verify: ContextVar[bool] = ContextVar("listen_speech_verifier", default=False)


def _owner():
    # Reuse the running job's resource and private tracer, never the global SDK.
    return telemetry._run if telemetry.enabled() else None


def _meters():
    if scope := _scope.get():
        return scope.meters()
    return None


@contextmanager
def command():
    """Own the service instruments for one CLI invocation, including watch mode."""
    common = os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT")
    metrics = bool(common or os.getenv("OTEL_EXPORTER_OTLP_METRICS_ENDPOINT"))
    traces = bool(common or os.getenv("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT"))
    if not metrics and not traces:
        yield
        return
    scope = _Scope(metrics=metrics, traces=traces)
    token = _scope.set(scope)
    try:
        yield
    finally:
        _scope.reset(token)
        scope.flush_traces()
        if scope.provider is not None:
            with suppress(*_SDK_ERRORS):
                scope.provider.shutdown(timeout_millis=400)


def flush_traces() -> None:
    """Finish any spans held for startup before shutting down the job provider."""
    if scope := _scope.get():
        scope.flush_traces()


@contextmanager
def verification():
    """Mark only the verifier request, without changing the transport signature."""
    token = _verify.set(True)
    try:
        yield
    finally:
        _verify.reset(token)


def speech_post(model: str):
    return post("speech.verify" if _verify.get() else "speech.first", model=model)


@dataclass
class _Response:
    status: int | None = None


_response: ContextVar[_Response | None] = ContextVar("service_response", default=None)


def response_status(code: int) -> None:
    if 100 <= code <= 599 and (response := _response.get()) is not None:
        response.status = code


def _error(error: Exception, status: int | None) -> str:
    if status is not None and status != 200:
        return str(status)
    if isinstance(error, TimeoutError):
        return "TimeoutError"
    if isinstance(error, OSError):
        return telemetry._failure(error)["exception.type"]
    if isinstance(error, HTTPException):
        return "HTTPException"
    if isinstance(error, (ValueError, KeyError, TypeError, OverflowError, AttributeError)):
        return "invalid_response"
    return "other"


@contextmanager
def post(role: str, *, model: str | None = None):
    """Time a request and read its reply without propagating context."""
    owner = _owner()
    if owner is None:
        yield
        return

    from opentelemetry import trace
    from opentelemetry.context import Context
    from opentelemetry.semconv.attributes.error_attributes import ERROR_TYPE
    from opentelemetry.semconv.attributes.http_attributes import (
        HTTP_REQUEST_METHOD,
        HTTP_RESPONSE_STATUS_CODE,
    )

    labels: dict[str, str | int] = {HTTP_REQUEST_METHOD: "POST", "radio.request.role": role}
    attrs = dict(labels)
    # Accept model identifiers, not paths, addresses or arbitrary configuration text.
    if isinstance(model, str) and re.fullmatch(
        r"[\w][\w.-]{0,63}(/[\w][\w.-]{0,63})?(:[\w.-]{1,32})?", model, re.ASCII
    ):
        attrs["gen_ai.request.model"] = model
    reader = diagnostics.reader_job.get()
    parent = (reader.token if reader else None) or diagnostics.token()
    context = Context()
    if parent:
        sc = trace.SpanContext(
            int(parent["traceId"], 16),
            int(parent["spanId"], 16),
            is_remote=False,
            trace_flags=trace.TraceFlags(parent["traceFlags"]),
        )
        context = trace.set_span_in_context(trace.NonRecordingSpan(sc), context)
    scope = _scope.get()
    span = None
    began = time.monotonic()
    if scope is None or scope.traces:
        with suppress(*_SDK_ERRORS):
            span = owner.tracer.start_span(
                "POST", context=context, kind=trace.SpanKind.CLIENT, attributes=attrs
            )
    response = _Response()
    token = _response.set(response)
    try:
        yield
    except Exception as exc:
        labels[ERROR_TYPE] = _error(exc, response.status)
        raise
    finally:
        elapsed = time.monotonic() - began
        stamp = time.time_ns()
        _response.reset(token)
        if response.status is not None:
            labels[HTTP_RESPONSE_STATUS_CODE] = response.status
        with suppress(*_SDK_ERRORS):
            if span is not None:
                span.set_attributes(labels)
                if ERROR_TYPE in labels:
                    span.set_status(trace.StatusCode.ERROR)
                if scope is None:
                    span.end(end_time=stamp)
                else:
                    scope.end(owner, span, stamp)
            if meters := _meters():
                meters.duration.record(elapsed, labels, context=context)


def transcript(outcome: str) -> None:
    if (meters := _meters()) is not None:
        if re.fullmatch(r"http_[1-5]\d\d", outcome, re.ASCII):
            outcome = outcome[:6] + "xx"
        if outcome in _OUTCOMES:
            with suppress(*_SDK_ERRORS):
                meters.transcripts.add(1, {"radio.outcome": outcome})


def embedding(tokens: int, day: float, lifetime: float) -> None:
    if (meters := _meters()) is not None:
        with suppress(*_SDK_ERRORS):
            if tokens:
                meters.tokens.add(tokens)
            meters.share.set(day, {"radio.budget.period": "day"})
            meters.share.set(lifetime, {"radio.budget.period": "lifetime"})
