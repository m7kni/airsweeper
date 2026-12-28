"""Opt-in service measurements. Pass only fixed roles, counts and response status."""

import os
import re
import time
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass
from http.client import HTTPException

from airsweeper import diagnostics, telemetry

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


class _Meters:
    def __init__(self, meter):
        from opentelemetry.semconv.metrics.http_metrics import HTTP_CLIENT_REQUEST_DURATION

        self.duration = meter.create_histogram(
            HTTP_CLIENT_REQUEST_DURATION, unit="s", explicit_bucket_boundaries_advisory=_BUCKETS
        )
        self.transcripts = meter.create_counter("radio.transcript.outcomes", unit="{call}")
        self.tokens = meter.create_counter("radio.embedding.tokens.sent", unit="{token}")
        self.share = meter.create_gauge("radio.embedding.budget.used", unit="1")


_meters: ContextVar[_Meters | None] = ContextVar("listen_service_meters", default=None)


def _owner():
    # Reuse the running job's resource and private tracer, never the global SDK.
    return telemetry._run if telemetry.enabled() else None


@contextmanager
def command():
    """Own the service instruments for one CLI invocation, including watch mode."""
    provider = meters = None
    if (owner := _owner()) and any(
        os.getenv(key)
        for key in ("OTEL_EXPORTER_OTLP_ENDPOINT", "OTEL_EXPORTER_OTLP_METRICS_ENDPOINT")
    ):
        # The job MeterProvider is private to its dispatch thread. Keep service
        # metrics on a separate reader with the same resource and opt-in rules.
        with suppress(*_SDK_ERRORS):
            from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
            from opentelemetry.sdk.metrics import MeterProvider
            from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader

            reader = PeriodicExportingMetricReader(
                OTLPMetricExporter(timeout=0.25),
                export_interval_millis=10000,
                export_timeout_millis=400,
            )
            provider = MeterProvider(
                resource=owner.tp.resource, metric_readers=[reader], shutdown_on_exit=False
            )
            meters = _Meters(provider.get_meter("airsweeper.listen.services"))
    token = _meters.set(meters)
    try:
        yield
    finally:
        _meters.reset(token)
        if provider is not None:
            with suppress(*_SDK_ERRORS):
                provider.shutdown(timeout_millis=400)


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
    """Time a request plus its response validation, without propagating context."""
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
    span = None
    began = time.monotonic()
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
        _response.reset(token)
        if response.status is not None:
            labels[HTTP_RESPONSE_STATUS_CODE] = response.status
        with suppress(*_SDK_ERRORS):
            if span is not None:
                span.set_attributes(labels)
                if ERROR_TYPE in labels:
                    span.set_status(trace.StatusCode.ERROR)
                span.end()
            if meters := _meters.get():
                meters.duration.record(elapsed, labels, context=context)


def transcript(outcome: str) -> None:
    if (meters := _meters.get()) is not None:
        if re.fullmatch(r"http_[1-5]\d\d", outcome, re.ASCII):
            outcome = outcome[:6] + "xx"
        if outcome in _OUTCOMES:
            with suppress(*_SDK_ERRORS):
                meters.transcripts.add(1, {"radio.outcome": outcome})


def embedding(tokens: int, day: float, lifetime: float) -> None:
    if (meters := _meters.get()) is not None:
        with suppress(*_SDK_ERRORS):
            if tokens:
                meters.tokens.add(tokens)
            meters.share.set(day, {"radio.budget.period": "day"})
            meters.share.set(lifetime, {"radio.budget.period": "lifetime"})
