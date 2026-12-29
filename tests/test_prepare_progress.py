"""A slow archive is not a stuck one. Exercise the real child and its watchdog."""

from __future__ import annotations

import time
from contextlib import closing
from pathlib import Path

import numpy as np
import pytest

from airsweeper import analyse
from airsweeper.cli import main
from airsweeper.config import Config, PassPlan, Radio, Storage
from airsweeper.record import Recorder
from airsweeper.sigmf import Reader, read_meta
from airsweeper.sources.synthetic import Synthetic
from airsweeper.storage import Folder
from tests.helpers import record
from tests.test_program import state

CONFIG = Config(storage=Storage(reserve_gb=0.001))


def _feed(folder: Folder, source: str) -> Path:
    if source == "sweep":
        radio = Radio("synthetic", "synthetic", gain=0.0, rate_hz=300_000)
        receiver = Synthetic()
        recorder = Recorder(folder, CONFIG, radio, [(radio, receiver.describe())], receiver)
        recorder.run([PassPlan("p", ((400.0, 400.1),), seconds=8, visits=1)])
    else:
        incoming = folder.root.parent / "incoming"
        record(incoming, [], seconds=8, rate_hz=50_000)[1].close()
        args = ["import", "--move", "--data", str(folder.root), str(incoming / "scene.sigmf-meta")]
        assert main(args) == 0
    (raw,) = folder.recordings.glob("*.sigmf-data")
    return raw


def _prepare(folder: Folder, monkeypatch: pytest.MonkeyPatch, fault: str) -> None:
    # Delay each real frame, or stop during the second with a partial already on disk.
    site = folder.root / "site"
    site.mkdir()
    started = site / "second"
    flushing = site / "flushing"
    (site / "sitecustomize.py").write_text(f"""
import os
import time
from pathlib import Path
from compression import zstd

compress = zstd.compress
frames = 0

def slow(*args, **kwargs):
    global frames
    frames += 1
    if frames == 2:
        Path({str(started)!r}).touch()
        if {fault!r} == 'crash':
            os._exit(17)
        if {fault!r} in ('stall', 'close'):
            time.sleep(60)
    time.sleep(0.25)
    return compress(*args, **kwargs)

zstd.compress = slow
fsync = os.fsync

def flush(fd):
    Path({str(flushing)!r}).touch()
    fsync(fd)

os.fsync = flush
""")
    monkeypatch.setenv("PYTHONPATH", str(site))
    with closing(analyse.Analyser(folder, CONFIG)) as runner:
        runner._start("prepare", "ready", "preparing", 1)
        (child,) = runner.children
        deadline = time.monotonic() + 20
        # Exclude interpreter startup from the test's short stall limit.
        while child.process.poll() is None and not started.exists():
            assert time.monotonic() < deadline
            time.sleep(0.02)
        assert started.exists()
        if fault == "close":
            return
        stall = analyse.STALL_S
        monkeypatch.setattr(analyse, "STALL_S", 1.0)
        while runner.children:
            assert time.monotonic() < deadline
            if flushing.exists():
                # The short limit is for compression. A busy disk may take over a second to flush.
                monkeypatch.setattr(analyse, "STALL_S", stall)
            runner._watch(child)
            time.sleep(0.02)


@pytest.mark.parametrize("source", ["import", "sweep"])
def test_slow_prepare_keeps_making_progress(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str
) -> None:
    folder = Folder(tmp_path / "data")
    raw = _feed(folder, source)
    samples = raw.read_bytes()
    _prepare(folder, monkeypatch, "slow")
    assert state(folder) == [("prepared", 0, None)]
    meta = read_meta(raw.with_suffix(".sigmf-meta"))
    assert not raw.exists()
    with Reader(folder.recordings, meta) as checked:
        values = checked.raw(0, meta.samples)
        if source == "sweep" and meta.format == "ci8":
            scaled = np.frombuffer(samples, "<i2").astype(np.float32) * np.float32(meta.scale)
            np.testing.assert_array_equal(values, np.clip(np.rint(scaled), -127, 127))
        else:
            assert values.tobytes() == samples


@pytest.mark.parametrize("fault", ["stall", "crash", "close"])
def test_interrupted_prepare_removes_only_its_partial(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    folder = Folder(tmp_path / "data")
    raw = _feed(folder, "import")
    samples = raw.read_bytes()
    sidecar = raw.with_suffix(".sigmf-meta")
    metadata = sidecar.read_bytes()
    other = folder.recordings / "tmpanother.zst.tmp"
    with other.open("wb") as writer:
        writer.write(b"before")
        writer.flush()
        _prepare(folder, monkeypatch, fault)
        writer.write(b"after")
    status, _, error = state(folder)[0]
    assert status == "ready"
    if fault != "close":
        assert ("took too long" if fault == "stall" else "failed") in error
    assert raw.read_bytes() == samples and sidecar.read_bytes() == metadata
    assert other.read_bytes() == b"beforeafter"
    assert set(folder.recordings.iterdir()) == {raw, sidecar, other}
