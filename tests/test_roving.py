"""Pass ownership and recording provenance across an invented unplug."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from threading import Barrier

import pytest

from airsweeper import cli, sigmf
from airsweeper.roving import Tuner, Watch, sweep
from airsweeper.sources.base import SourceError
from airsweeper.sources.session import SessionConfig, SourceSession
from airsweeper.sources.synthetic_session import SyntheticStream

A = Tuner("a", "beam", 1)
B = Tuner("b", "beam", 2)
JOB = Watch(100_000_000, 48_000, 2, antenna="beam")


def test_parallel_rovers_take_over_unfinished_work(tmp_path: Path) -> None:
    together = Barrier(2, timeout=5)
    jobs = [replace(JOB, centre_hz=JOB.centre_hz + n * 1000) for n in range(4)]
    first_attempt = {A.label, B.label}

    def start(radio: Tuner, config: SessionConfig) -> SourceSession:
        if radio.label in first_attempt:
            first_attempt.remove(radio.label)
            together.wait()
        if radio == A:
            raise SourceError("unplugged")
        return SyntheticStream(JOB.centre_hz, 128).start(config)

    saved = list(sweep(jobs, lambda: [A, B], start, tmp_path, workers=2))
    assert not first_attempt
    assert all(radio == B for radio, _ in saved)
    assert sorted(m.centre_hz for _, m in saved) == [job.centre_hz for job in jobs]
    assert len(list(tmp_path.glob("*.sigmf-meta"))) == len(jobs)


def test_unplug_and_steal(tmp_path: Path) -> None:
    online = [A, B]
    source = SyntheticStream(JOB.centre_hz, 128)

    def start(radio: Tuner, config: SessionConfig) -> SourceSession:
        stream = source.start(config)
        if radio == A and config.centre_hz == JOB.centre_hz + 2000:
            online.remove(A)
            stream.stop()  # unplug before the first read of the third slice
        return stream

    jobs = [replace(JOB, centre_hz=JOB.centre_hz + n * 1000) for n in range(6)]
    jobs[-1] = replace(jobs[-1], gain=0)
    saved = list(sweep(jobs, lambda: online, start, tmp_path))
    assert online == [B]
    assert [radio for radio, _ in saved] == [A, B, B, B, B, B]
    metadata = [sigmf.read_meta(sigmf.meta_path(tmp_path, m.name)) for _, m in saved]
    assert [m.centre_hz for m in metadata] == [job.centre_hz for job in jobs]
    assert [m.gain for m in metadata] == [1, 2, 2, 2, 2, 0]
    assert [m.radio for m in metadata] == ["a", "b", "b", "b", "b", "b"]
    assert all(m.samples == 256 for m in metadata)
    assert len(list(tmp_path.glob("*.sigmf-meta"))) == 6


@pytest.mark.parametrize(
    "spare",
    [
        replace(B, antenna="local"),
        replace(B, reserved=True),
        replace(B, pinned=True),
        replace(B, label="other"),
    ],
)
def test_no_cross_contamination(tmp_path: Path, spare: Tuner) -> None:
    def start(radio: Tuner, config: SessionConfig) -> SourceSession:
        assert radio == A
        raise SourceError("stalled")

    with pytest.raises(SourceError, match=r"no eligible tuner.*stalled"):
        list(sweep([replace(JOB, radios=("a", "b"))], lambda: [A, spare], start, tmp_path))
    assert not list(tmp_path.iterdir())


def test_agent_roves(tmp_path: Path) -> None:
    plan = tmp_path / "watch.toml"
    plan.write_text("""
[[tuner]]
label = "a"
antenna = "local"
[[tuner]]
label = "b"
antenna = "beam"
[[watch]]
centre_hz = 100000000
rate_hz = 48000
chunks = 2
radios = ["a", "b"]
antenna = "beam"
gain = 4
""")
    assert cli.main(["agent", "--synthetic", "--roving", str(plan), "--data", str(tmp_path)]) == 0
    (path,) = (tmp_path / "recordings").glob("*.sigmf-meta")
    meta = sigmf.read_meta(path)
    assert (meta.radio, meta.gain, meta.samples) == ("b", 4, 32768)
