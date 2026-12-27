"""What happens to a recording when a detector goes wrong, and what counts as part of another signal."""

from __future__ import annotations

import os
import sys
import threading
from collections.abc import Iterable, Mapping
from dataclasses import replace
from pathlib import Path
from typing import Literal

import pytest

from airsweeper import diagnostics, examine
from airsweeper.detectors.base import Context, SliceSubject, ToolError, run_tool
from airsweeper.detectors.burst_formats import BurstFormats
from airsweeper.model import Candidate, Certainty, Evidence, Fact
from airsweeper.synth import generators
from airsweeper.synth.scene import Placement
from airsweeper.telemetry import Job
from tests.helpers import CENTRE, record, tone


class Slice:
    name = "fake"
    version = 1
    scope: Literal["slice"] = "slice"
    types = ("am-voice",)
    needs: tuple[str, ...] = ()
    facts: Mapping[str, Fact] = {}

    def __init__(self, error: Exception | None = None) -> None:
        self.error = error

    def wants(self, candidate: Candidate) -> bool:
        return True

    def examine(self, subject: SliceSubject, context: Context) -> Iterable[Evidence]:
        if self.error:
            raise self.error
        main = max(subject.candidates, key=lambda c: c.snr_db)
        covers = (main.centre_hz - 50_000, main.centre_hz + 50_000)
        yield Evidence("am-voice", Certainty.MEASURED, 1.0, {}, main, covers=covers)


def _run(folder: Path, monkeypatch: pytest.MonkeyPatch, detector: Slice) -> examine.Analysis:
    low, high = Placement(tone(), CENTRE + 100_000, 30), Placement(tone(), CENTRE + 130_000, 20)
    _, reader = record(folder, [low, high])
    monkeypatch.setattr(examine, "detectors", lambda: (detector,))
    with reader:
        return examine.Examiner(reader).run()


def test_a_crash_is_reported_without_its_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    analysis = _run(tmp_path, monkeypatch, Slice(ValueError("a decoded message")))
    assert analysis.errors == ("fake: ValueError",)
    assert len(analysis.observations) == 2


def test_a_program_is_told_only_the_name_of_its_input() -> None:
    # rtl_433 takes "250k" or "am" anywhere in the path for a setting, and a random folder has those now and then
    assert (
        run_tool(["echo", "{input}"], b"", "_433.920M_250k.cs16", 5)
        == b"input_433.920M_250k.cs16\n"
    )


def test_detector_program_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EXAMPLE_PARENT", "parent only")
    script = """import os
print(os.path.samefile(os.environ["HOME"], "."), "EXAMPLE_PARENT" in os.environ)
"""
    assert run_tool([sys.executable, "-c", script], b"", ".dat", 5) == b"True False\n"


def test_a_failed_program_is_reported(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    analysis = _run(tmp_path, monkeypatch, Slice(ToolError("rtl_433", "exit 1")))
    assert analysis.errors == ("fake: rtl_433: exit 1",)


def test_parts_of_a_named_signal_are_marked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    analysis = _run(tmp_path, monkeypatch, Slice())
    assert [(o.named.type, o.inside) for o in analysis.observations] == [
        ("am-voice", False),
        (None, True),
    ]
    assert analysis.errors == ()


@pytest.fixture
def busy(tmp_path, monkeypatch):
    # Exercise the large-batch path with two small but decodable signals.
    monkeypatch.setattr(examine, "PARALLEL_BATCH_BYTES", 1)
    monkeypatch.setattr(os, "process_cpu_count", lambda: 2)
    placed = [
        Placement(generators()["mbus-2400"], 150_080_000, 25),
        Placement(generators()["pocsag"], 149_920_000, 25),
    ]
    _, reader = record(tmp_path, placed, seconds=4, centre_hz=150_000_000, rate_hz=500_000)
    with reader:
        yield reader


def test_parallel_results_and_diagnostics_match_serial_with_read_only_inputs(busy) -> None:
    threads = set()
    steps = []

    class Checked(examine.Examiner):
        def ask(self, detector, subject, *, parallel=False):
            if parallel:
                threads.add(threading.current_thread())
                for name in ("iq", "active", "active_iq", "envelope", "phase_step_hz"):
                    # Check that both groups see already prepared arrays.
                    vars(subject)[name].flags.writeable = False
                assert "pieces" in vars(subject)
            return super().ask(detector, subject, parallel=parallel)

    def step(name):
        assert threading.current_thread() is threading.main_thread()
        steps.append(name)

    def run(serial):
        active = diagnostics.Activity(Job())
        before = diagnostics._current.set(active)
        try:
            result = Checked(busy, serial=serial, step=step, store_content_for=("pocsag",)).run()
        finally:
            diagnostics._current.reset(before)
        return replace(result, took_s=0), active

    expected, baseline = run(True)
    assert "parallel" not in steps
    steps.clear()
    actual, parallel = run(False)
    assert actual == expected
    assert not actual.errors and not actual.not_examined
    assert parallel.checks == baseline.checks
    assert parallel.checks["mbus-2400"] and parallel.checks["pocsag"]
    assert parallel.checking.keys() == baseline.checking.keys()
    assert parallel.decoding.keys() == baseline.decoding.keys()
    assert all(t > 0 for t in (*parallel.checking.values(), *parallel.decoding.values()))
    assert steps.count("parallel") > 2
    assert threading.main_thread() in threads and len(threads) == 2
    assert not any(t.is_alive() for t in threads if t is not threading.main_thread())


def test_helper_memory_error_keeps_other_results_and_respects_deadline(busy, monkeypatch) -> None:
    def fail(*_):
        assert threading.current_thread() is not threading.main_thread()
        raise MemoryError("private")

    monkeypatch.setattr(BurstFormats, "examine", fail)
    result = examine.Examiner(busy, deadline=0).run()
    assert result.errors == ("burst-formats: MemoryError",)
    assert result.not_examined == 1
    hits = [f for o in result.observations for f in o.findings]
    assert any(f.detector == "burst-formats" and f.error == "MemoryError" for f in hits)
    assert any(f.evidence and f.evidence.certainty == Certainty.DECODED for f in hits)


def test_unhandled_helper_failure_propagates_after_shutdown(busy) -> None:
    failed = []

    class Broken(examine.Examiner):
        def ask(self, detector, subject, *, parallel=False):
            if threading.current_thread() is not threading.main_thread():
                failed.append(threading.current_thread())
                raise RuntimeError("outside detector")
            return super().ask(detector, subject, parallel=parallel)

    with pytest.raises(RuntimeError, match="outside detector"):
        Broken(busy).run()
    assert failed and not any(t.is_alive() for t in failed)


@pytest.mark.parametrize("reason", ["one core", "external program", "small batch"])
def test_serial_fallback_keeps_individual_detector_steps(busy, monkeypatch, reason) -> None:
    if reason == "one core":
        monkeypatch.setattr(os, "process_cpu_count", lambda: 1)
    elif reason == "external program":
        monkeypatch.setattr(BurstFormats, "needs", ("echo",))
    else:
        monkeypatch.setattr(examine, "PARALLEL_BATCH_BYTES", 10**9)
    steps = []
    result = examine.Examiner(busy, step=steps.append).run()
    assert not result.errors
    assert "detector:burst-formats" in steps
    assert "parallel" not in steps
