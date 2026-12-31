"""Bounded harvest gauge delivery, directly or through a private shared directory."""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import math
import os
import queue
import re
import secrets
import stat
import tempfile
import threading
import time
from pathlib import Path

_NODE = re.compile(r"[a-z][a-z0-9_-]{0,23}")
_PLAN = re.compile(r"[0-9a-f]{16}")
_PASS = {
    "passes.done": "{pass}",
    "passes.open": "{pass}",
    "passes.left": "{pass}",
    "progress": "s",
    "paused": "1",
}
_QUEUE = {
    "files.done": "{file}",
    "files.waiting": "{file}",
    "files.open": "{file}",
    "seconds.waiting": "s",
    "finish": "s",
    "node.open": "{job}",
    "node.done": "{file}",
}
_MACHINE = {"processors": "{processor}", "load": "{process}", "memory": "By"}
_ERRORS = (OSError, ValueError, TypeError, OverflowError, ImportError, RuntimeError, AttributeError)


def _machine():
    values = {}
    if count := os.cpu_count():
        values["processors"] = count
    with contextlib.suppress(OSError, AttributeError):
        values["load"] = os.getloadavg()[0]
    with contextlib.suppress(OSError, AttributeError, ValueError):
        pages = os.sysconf("SC_PHYS_PAGES")
        if pages > 0:
            values["memory"] = pages * os.sysconf("SC_PAGE_SIZE")
    return values


def _valid(row):
    if not isinstance(row, dict) or row.keys() != {"node", "plan", "time_ns", "values"}:
        return False
    node, plan, stamp, values = row["node"], row["plan"], row["time_ns"], row["values"]
    return (
        isinstance(node, str)
        and _NODE.fullmatch(node)
        and isinstance(plan, str)
        and _PLAN.fullmatch(plan)
        and type(stamp) is int
        and 0 < stamp < 2**63
        and isinstance(values, dict)
        and _PASS.keys() <= values.keys() <= (_PASS | _MACHINE | _QUEUE).keys()
        and all(
            (
                type(value) is int
                or (
                    key in {"load", "progress", "seconds.waiting", "finish"}
                    and type(value) is float
                )
            )
            and 0 <= value < 2**63
            and math.isfinite(value)
            for key, value in values.items()
        )
        and values["paused"] in (0, 1)
    )


def _export(row):
    # Build SDK data points rather than setting a gauge now: the timestamp is
    # the observation on the worker, not the relay's collection time.
    from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
    from opentelemetry.sdk.metrics.export import (
        Gauge,
        Metric,
        MetricExportResult,
        MetricsData,
        NumberDataPoint,
        ResourceMetrics,
        ScopeMetrics,
    )
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.util.instrumentation import InstrumentationScope

    labels = {"radio.node": row["node"], "radio.program": "radio-harvest"}
    resource = Resource(
        {"service.name": "radio-harvest", "service.namespace": "airsweeper", **labels}
    )
    metrics = []
    for key, value in row["values"].items():
        attrs = labels if key in _MACHINE else {**labels, "radio.plan": row["plan"]}
        point = NumberDataPoint(attrs, 0, row["time_ns"], value)
        metrics.append(
            Metric("radio.harvest." + key, "", (_PASS | _MACHINE | _QUEUE)[key], Gauge([point]))
        )
    scope = ScopeMetrics(InstrumentationScope("airsweeper.harvest"), metrics, "")
    data = MetricsData([ResourceMetrics(resource, [scope], "")])
    exporter = OTLPMetricExporter(timeout=2)
    try:
        return exporter.export(data) == MetricExportResult.SUCCESS
    finally:
        exporter.shutdown()


def _endpoint():
    return os.getenv("OTEL_EXPORTER_OTLP_METRICS_ENDPOINT") or os.getenv(
        "OTEL_EXPORTER_OTLP_ENDPOINT"
    )


def _disabled():
    return os.getenv("OTEL_SDK_DISABLED", "").lower() == "true"


def _write(directory, row):
    with tempfile.NamedTemporaryFile(dir=directory, mode="w", delete_on_close=False) as handle:
        json.dump(row, handle, allow_nan=False)
        handle.close()
        path = Path(handle.name)
        path.replace(directory / f"{row['time_ns']:019d}-{secrets.token_hex(8)}.gauge")


def _snapshot(node, plan, values, stamp):
    return {
        "node": node,
        "time_ns": stamp,
        "plan": hashlib.sha256(plan.encode()).hexdigest()[:16],
        "values": values,
    }


def observing():
    """A standalone database observer sends directly, never via a worker spool."""
    return not _disabled() and bool(_endpoint())


def observe(node, plan, values, stamp):
    """Send an observed queue without attributing this machine to a remote node."""
    if observing():
        with contextlib.suppress(*_ERRORS):
            row = _snapshot(node, plan, values, stamp)
            return bool(_valid(row) and _export(row))
    return False


class Reporter:
    """One coordinator per node. Call report with whole-plan counts, never worker deltas."""

    def __init__(self, node: str):
        self.node = node
        self.directory = os.getenv("AIRSWEEPER_HARVEST_METRICS_DIR")
        self.pending = queue.Queue(maxsize=65)  # Reserve one slot for shutdown.
        self.thread = None
        if _disabled() or not _NODE.fullmatch(node) or not (self.directory or _endpoint()):
            return
        thread = threading.Thread(target=self._send, daemon=True, name="harvest-metrics")
        try:
            thread.start()
        except RuntimeError:
            return
        self.thread = thread

    @property
    def enabled(self):
        """Skip optional queries when neither delivery route is available."""
        return self.thread is not None

    def report(
        self, plan: str, *, done: int, opened: int, left: int, progress: float, paused: bool
    ):
        """Progress is Unix seconds (zero if unknown). Left includes in-flight passes."""
        self.snapshot(
            plan,
            {
                "passes.done": done,
                "passes.open": opened,
                "passes.left": left,
                "progress": progress,
                "paused": int(paused),
            },
        )

    def snapshot(self, plan, values):
        """Queue absolute readings without waiting for the exporter."""
        if self.thread is None or self.pending.qsize() >= 64:
            return
        with contextlib.suppress(queue.Full):
            self.pending.put_nowait(_snapshot(self.node, plan, dict(values), time.time_ns()))

    def _send(self):
        while (row := self.pending.get()) is not None:
            with contextlib.suppress(*_ERRORS):
                row["values"].update(_machine())
                if _valid(row):
                    if self.directory:
                        _write(Path(self.directory), row)
                    else:
                        _export(row)

    def close(self):
        """Bound the final drain even if shared storage or the receiver hangs."""
        if self.thread is not None:
            with contextlib.suppress(queue.Full):
                self.pending.put_nowait(None)
            self.thread.join(timeout=0.85)
            self.thread = None


def _read(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        data = stream.read(4097)
        return json.loads(data) if len(data) <= 4096 else None


def main(argv=None):
    """Drain completed files once. Only the trusted relay needs an OTLP endpoint."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--node", required=True, action="append", help="approved public alias")
    args = parser.parse_args(argv)
    if _disabled() or not _endpoint():
        parser.error("enable an OTLP metrics endpoint on the relay")
    failed = False
    deferred = set()
    for path in sorted(args.directory.glob("*.gauge")):
        if not re.fullmatch(r"[0-9]{19}-[a-f0-9]{16}\.gauge", path.name):
            continue
        try:
            row = _read(path)
            if not _valid(row) or row["node"] not in args.node:
                failed = True
                continue
            node = row["node"]
            if node in deferred:
                continue
            # Machine gauges share a series across plans. Only advance this
            # node once both delivery and removal of the older file succeed.
            deferred.add(node)
            if not _export(row):
                failed = True
                continue
            path.unlink()
            deferred.remove(node)
        except (*_ERRORS, RecursionError):
            failed = True
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())
