"""Opt-in OTLP signals for viewer background work, with no payload or error text."""

from __future__ import annotations

import os
import time
from collections.abc import Generator
from contextlib import ExitStack, contextmanager
from typing import TYPE_CHECKING
from uuid import uuid4

from airsweeper import __version__

if TYPE_CHECKING:
    from opentelemetry.trace import Tracer

_METRICS = {
    "queue.waiting": ("gauge", "{job}"),
    "queue.oldest": ("gauge", "s"),
    "job.duration": ("histogram", "s"),
    "job.outcomes": ("counter", "{job}"),
    "tick.duration": ("histogram", "s"),
    "tick.outcomes": ("counter", "{tick}"),
    "worker.restarts": ("counter", "{restart}"),
    "refresh.due": ("gauge", "{recording}"),
    "refresh.set_aside": ("gauge", "{recording}"),
    "refresh.step.duration": ("histogram", "s"),
    "refresh.step.failures": ("counter", "{step}"),
    "alert.digests": ("counter", "{digest}"),
}


class Signals:
    """A process's worker or supervisor instruments. Only callers in this package write them."""

    def __init__(self) -> None:
        self.tracer: Tracer | None = None
        self.metrics = {}
        self.aside = 0
        self.completed: float | None = None

    def gauge(self, name: str, value: float, **labels: str) -> None:
        if meter := self.metrics.get(name):
            meter.set(value, labels)

    def count(self, name: str, **labels: str) -> None:
        if meter := self.metrics.get(name):
            meter.add(1, labels)

    def duration(self, name: str, began: float, **labels: str) -> None:
        if meter := self.metrics.get(name):
            meter.record(time.monotonic() - began, labels)

    def refresh_step(self, name: str, began: float, outcome: str) -> None:
        self.duration("refresh.step.duration", began, step=name, outcome=outcome)
        if outcome == "failed":
            self.count("refresh.step.failures", step=name)

    @contextmanager
    def tick(self, name: str) -> Generator[None]:
        began = time.monotonic()
        outcome = "ok"
        try:
            yield
        except Exception:
            outcome = "failed"
            raise
        finally:
            self.duration("tick.duration", began, tick=name, outcome=outcome)
            self.count("tick.outcomes", tick=name, outcome=outcome)


work = Signals()


@contextmanager
def exporting(role: str) -> Generator[Signals]:
    """Collect viewer-only instruments, leaving common child events to telemetry.Job."""
    signals = Signals()
    if os.getenv("OTEL_SDK_DISABLED", "").lower() == "true":
        yield signals
        return
    endpoint = os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT")
    traces = endpoint or os.getenv("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT")
    metrics = endpoint or os.getenv("OTEL_EXPORTER_OTLP_METRICS_ENDPOINT")
    if not traces and not metrics:
        yield signals
        return

    with ExitStack() as stack:
        try:
            from opentelemetry.metrics import Observation
            from opentelemetry.sdk.resources import OTELResourceDetector, Resource

            # Only explicitly configured resource attributes, never host detection.
            resource = Resource(
                {
                    **OTELResourceDetector().detect().attributes,
                    "service.name": "radio-viewer",
                    "service.namespace": "airsweeper",
                    "service.version": __version__,
                    "service.instance.id": str(uuid4()),
                    "viewer.role": role,
                }
            )
            if traces and role == "worker":
                from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
                from opentelemetry.sdk.trace import TracerProvider
                from opentelemetry.sdk.trace.export import BatchSpanProcessor

                provider = TracerProvider(resource=resource, shutdown_on_exit=False)
                stack.callback(provider.shutdown)
                provider.add_span_processor(
                    BatchSpanProcessor(
                        OTLPSpanExporter(timeout=0.25),
                        max_queue_size=512,
                        max_export_batch_size=128,
                    )
                )
                signals.tracer = provider.get_tracer("airsweeper.viewer.work")
            if metrics:
                from opentelemetry.exporter.otlp.proto.http.metric_exporter import (
                    OTLPMetricExporter,
                )
                from opentelemetry.sdk.metrics import MeterProvider
                from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader

                reader = PeriodicExportingMetricReader(
                    OTLPMetricExporter(timeout=0.25), export_interval_millis=5000
                )
                meters = MeterProvider(
                    resource=resource, metric_readers=[reader], shutdown_on_exit=False
                )
                stack.callback(meters.shutdown, timeout_millis=500)
                meter = meters.get_meter("airsweeper.viewer.work")
                for name, (method, unit) in _METRICS.items():
                    if (role == "supervisor") == (name == "worker.restarts"):
                        signals.metrics[name] = getattr(meter, f"create_{method}")(
                            f"viewer.{name}", unit=unit
                        )
                if role == "worker":

                    def age(_options):
                        if signals.completed is not None:
                            yield Observation(time.monotonic() - signals.completed)

                    meter.create_observable_gauge("viewer.refresh.age", [age], unit="s")
        except ImportError, OSError, RuntimeError, TypeError, ValueError:
            # An optional SDK or its configuration must not stop the viewer.
            signals = Signals()
        yield signals
