"""A callback burst while the continuous recorder is inside a file write."""

from collections.abc import Callable
from pathlib import Path
from threading import Event

import numpy as np
import pytest

from airsweeper import continuous, sigmf
from airsweeper.config import Radio
from airsweeper.sources.base import RadioInfo, SourceError
from airsweeper.sources.push import PushSource
from airsweeper.sources.session import SessionConfig

_RATE = 10_000_000
_BLOCK = 100_000


class _Receiver(PushSource):
    stopped = False

    def describe(self) -> RadioInfo:
        return RadioInfo("synthetic", 1, 200_000_000, (_RATE, 40_000_000), 1.0, (0,), "ci16_le")

    def _begin(self, config: SessionConfig, deliver: Callable[[bytes], None]) -> None:
        self.deliver = deliver
        deliver(bytes(500_000 * 4))  # settling
        deliver(bytes(_BLOCK * 4))

    def _end(self) -> None:
        self.stopped = True

    def _tune(self, centre_hz: int) -> None:
        raise AssertionError

    def _gain(self, gain: float) -> None:
        raise AssertionError

    def close(self) -> None:
        assert self.stopped


@pytest.mark.parametrize("scenario", ["ordered", "overflow", "loss", "cancel"])
def test_watch_write_stall(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    scenario: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    folder = tmp_path / "spool"
    folder.mkdir()
    receiver = _Receiver()
    monkeypatch.setattr(continuous.sources, "open_source", lambda radio: receiver)
    stop = Event()
    original = Path.open

    def open_file(path, *args, **kwargs):
        out = original(path, *args, **kwargs)
        if path.suffix == ".part":
            write = out.write

            def stall(data):
                # No sleep or thread race: a second of samples arrives before
                # the first write can return to the reader.
                out.write = write
                for n in range(1, 101):
                    receiver.deliver(np.full(2 * _BLOCK, n, dtype=np.int16).tobytes())
                if scenario == "overflow":
                    for _ in range(100):
                        receiver.deliver(bytes(_BLOCK * 4))
                elif scenario == "loss":
                    receiver.deliver(b"")
                elif scenario == "cancel":
                    stop.set()
                return write(data)

            out.write = stall
        return out

    monkeypatch.setattr(Path, "open", open_file)
    radio = Radio("test", "synthetic", rate_hz=_RATE, gain=0, bias_t=False)
    dwell = continuous.Dwell(100_000_000, 1.01)
    continuous._capture(folder, radio, dwell, stop, continuous._Health())
    report = capsys.readouterr().out
    if scenario in ("overflow", "loss"):
        assert "lost_samples=unknown" in report and "rejected_watches=1" in report
    else:
        assert "rejected_watches=1" not in report
    if scenario != "ordered":
        assert not list(folder.glob("*.sigmf-*"))
        assert not list(folder.glob("*.part"))
        return
    (sidecar,) = folder.glob("*.sigmf-meta")
    meta = sigmf.read_meta(sidecar)
    assert (meta.format, meta.samples) == ("ci16_le", 10_100_000)
    with (folder / meta.file).open("rb") as data:
        for n in range(101):
            assert data.read(_BLOCK * 4) == np.full(2 * _BLOCK, n, dtype="<i2").tobytes()
        assert not data.read(1)


@pytest.mark.parametrize(
    ("rate", "recording", "count", "size"),
    [
        (_RATE, False, 33, 4),  # live latency bound
        (_RATE, True, 4097, 4),  # tiny callback overhead
        (_RATE, True, 12, 4_000_000),  # more than a second plus alignment
        (40_000_000, True, 17, 4_000_000),  # less than a second but over 64 MiB
    ],
)
def test_callback_limits(rate: int, recording: bool, count: int, size: int) -> None:
    receiver = _Receiver()
    stream = receiver.start(SessionConfig(100_000_000, rate, 0, recording_buffer=recording))
    try:
        if rate == 40_000_000:
            receiver.deliver(bytes(4_000_000))
            receiver.deliver(bytes(4_000_000))
        assert next(stream).first == 0
        block = bytes(size)
        for _ in range(count):
            receiver.deliver(block)
        with pytest.raises(SourceError, match="lost"):
            next(stream)
    finally:
        stream.stop()
