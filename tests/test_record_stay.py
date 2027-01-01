"""A long stay on one frequency loses no samples where the recorder starts a new file."""

from __future__ import annotations

import ctypes
import threading
from collections.abc import Callable
from datetime import datetime, timedelta
from itertools import pairwise
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from airsweeper import plan, record, sources
from airsweeper.catalogue import Catalogue
from airsweeper.cli import main
from airsweeper.sigmf import Meta, Reader, archive, read_meta
from airsweeper.sources import stay
from airsweeper.sources.airspy import Airspy, _Transfer
from airsweeper.sources.base import Pace, RadioInfo, Source
from airsweeper.sources.push import PushSource
from airsweeper.sources.rtlsdr import RtlSdr
from airsweeper.sources.session import SessionConfig
from airsweeper.sources.synthetic import Synthetic
from airsweeper.storage import Folder
from tests.test_sources import SLOW, Library, _jumps, _radio

RATE = 2_500_000


@pytest.fixture
def run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Callable[..., Folder]:
    monkeypatch.delenv(sources.FOUND, raising=False)
    monkeypatch.setenv("OTEL_SDK_DISABLED", "true")
    monkeypatch.setattr(record.time, "sleep", lambda _: None)

    def go(
        source: Source, rate: int, seconds: float, longest: float, gain: float = 7, code: int = 0
    ) -> Folder:
        monkeypatch.setattr(plan, "LONGEST_S", longest)
        monkeypatch.setattr(sources, "open_source", lambda radio: source)
        folder = Folder(tmp_path)
        folder.config.write_text(f"""[storage]
reserve_gb = 0
[[radio]]
label = "one"
driver = "synthetic"
rate_hz = {rate}
gain = {gain}
[[pass]]
name = "long"
ranges_mhz = [[100.0, 100.1]]
seconds = {seconds}
""")
        assert main(["record", "--data", str(tmp_path)]) == code
        return folder

    return go


def saved(folder: Folder) -> list[Meta]:
    metas = [read_meta(path) for path in folder.recordings.glob("*.sigmf-meta")]
    assert not list(folder.recordings.glob("*.part"))
    with_rows = Catalogue(folder.catalogue, readonly=True)
    try:
        assert {row["name"] for row in with_rows.rows("SELECT name FROM recording")} == {
            meta.name for meta in metas
        }
    finally:
        with_rows.close()
    return sorted(metas, key=lambda meta: meta.part)


def numbers(folder: Path, metas: list[Meta]) -> np.ndarray:
    return np.concatenate([np.fromfile(folder / meta.file, np.uint32) for meta in metas])


def test_airspy_files_continue_sample_by_sample_and_join(
    run: Callable[..., Folder], tmp_path: Path
) -> None:
    library = Library()
    folder = run(Airspy(library=library), RATE, 0.9, 0.2)
    metas = saved(folder)
    assert [meta.samples for meta in metas] == [RATE // 5] * 4 + [RATE // 10]
    received = numbers(folder.recordings, metas)
    assert np.array_equal(received, np.arange(received[0], received[0] + 9 * RATE // 10))
    assert library.calls.count(("airspy_start_rx", 0)) == 1
    assert [meta.follows for meta in metas] == ["", *(meta.name for meta in metas[:-1])]
    assert all(meta.rf_chain == {"bias_t": False} and meta.dropped == 0 for meta in metas)
    first = datetime.fromisoformat(metas[0].start)
    for meta in metas:
        late = datetime.fromisoformat(meta.start) - first - timedelta(seconds=0.2 * meta.part)
        assert abs(late) <= timedelta(milliseconds=1)

    assert main(["join", str(folder.recordings), "--out", str(tmp_path / "whole")]) == 0
    (path,) = (tmp_path / "whole").glob("*.sigmf-meta")
    whole = read_meta(path)
    assert (whole.samples, whole.start, whole.follows) == (received.size, metas[0].start, "")
    assert np.array_equal(numbers(path.parent, [whole]), received)


def test_a_loss_is_noted_in_its_own_file_and_moves_the_next_start(
    run: Callable[..., Folder], tmp_path: Path
) -> None:
    lost = RATE // 50
    folder = run(Airspy(library=Library(drop=lost)), RATE, 0.3, 0.1)
    metas = saved(folder)
    ((number, gap),) = [(meta.part, gap) for meta in metas for gap in meta.gaps]
    assert gap[1] == lost and [meta.dropped for meta in metas].count(0) == 2
    begins = [datetime.fromisoformat(meta.start) for meta in metas]
    for before, after in pairwise(metas):
        spent = (begins[after.part] - begins[before.part]).total_seconds()
        assert spent == pytest.approx(0.12 if before.part == number else 0.1, abs=0.0011)
    assert main(["join", str(folder.recordings), "--out", str(tmp_path / "whole")]) == 0
    (path,) = (tmp_path / "whole").glob("*.sigmf-meta")
    assert read_meta(path).gaps == ((number * RATE // 10 + gap[0], lost),)


class Stalling(Library):
    """The radio falls silent during its first reception, and works after that."""

    starts = 0

    def airspy_start_rx(self, device: Any, callback: Any, context: Any) -> int:
        self.starts += 1
        if self.starts > 1:
            return super().airspy_start_rx(device, callback, context)
        self.calls.append(("airspy_start_rx", 0))

        def send() -> None:
            block = np.arange(RATE // 4, dtype=np.uint32)
            callback(ctypes.pointer(_Transfer(None, None, block.ctypes.data, block.size, 0, 2)))

        self.thread = threading.Thread(target=send)
        self.thread.start()
        return 0


def test_files_that_were_whole_survive_a_radio_that_stops(
    run: Callable[..., Folder], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(stay, "QUIET_S", 0.3)
    folder = run(Airspy(library=Stalling()), RATE, 0.5, 0.1)
    metas = saved(folder)
    # 0.25 s arrived, and the radio drops the first 0.05 s: two whole files.
    assert [meta.follows for meta in metas] == ["", metas[0].name, "", metas[2].name, metas[3].name]
    for group in (metas[:2], metas[2:]):
        received = numbers(folder.recordings, group)
        assert np.array_equal(np.diff(received), np.ones(received.size - 1))


def test_no_room_ends_the_stay_after_a_whole_file(
    run: Callable[..., Folder], monkeypatch: pytest.MonkeyPatch
) -> None:
    library = Library()
    asked = []

    def room(*args: Any, **kwargs: Any) -> str | None:
        asked.append(1)
        return "full" if len(asked) in (3, 4) else None

    monkeypatch.setattr(record, "lacks_room", room)
    metas = saved(run(Airspy(library=library), RATE, 0.4, 0.1))
    assert [bool(meta.follows) for meta in metas] == [False, True, False, True]
    assert library.calls.count(("airspy_start_rx", 0)) == 2


def test_rtlsdr_publishes_while_it_receives_and_places_a_loss(
    run: Callable[..., Folder], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _radio(tmp_path, monkeypatch, queue_s=0.1, pauses=[(1.5, 0.5)])
    seen = []
    keep = record.Recorder._keep

    def noted(self: Any, *args: Any) -> str:
        seen.append((args[4], [p.stat().st_size for p in args[7].parent.glob("stay4_*.part")]))
        return keep(self, *args)

    monkeypatch.setattr(record.Recorder, "_keep", noted)
    folder = run(RtlSdr(), SLOW, 5.0, 1.0, gain=28)
    metas = saved(folder)
    assert [part for part, _ in seen] == [0, 1, 2, 3, 4]
    assert not seen[0][1]  # the last file did not exist yet
    data = b"".join((folder.recordings / meta.file).read_bytes() for meta in metas)
    ((place, lost),) = _jumps(data)
    number = place // SLOW
    assert lost > 0.3 * SLOW
    # The clock needs more than two seconds to judge a file, so not the last two of these.
    for meta in metas[:-2]:
        assert meta.dropped is not None
        assert abs(meta.dropped - (lost if meta.part == number else 0)) < 0.05 * SLOW


class Pushing(PushSource):
    """Callbacks with a rising count, as the HydraSDR, Airspy HF+ and ka9q drivers deliver them."""

    def describe(self) -> RadioInfo:
        return RadioInfo("synthetic", 0, 2**31, (RATE,), 0.8, (7.0,), "ci16_le")

    def _begin(self, config: SessionConfig, deliver: Callable[[bytes], None]) -> None:
        self.running = threading.Event()

        def send() -> None:
            sent = 0
            while not self.running.wait(0.002):
                deliver(np.arange(sent, sent + 50_000, dtype="<u4").tobytes())
                sent += 50_000

        self.thread = threading.Thread(target=send)
        self.thread.start()

    def _end(self) -> None:
        self.running.set()
        self.thread.join()

    def _tune(self, centre_hz: int) -> None: ...

    def _gain(self, gain: float) -> None: ...

    def close(self) -> None: ...


def test_callback_drivers_continue_sample_by_sample(run: Callable[..., Folder]) -> None:
    folder = run(Pushing(), RATE, 0.5, 0.2)
    metas = saved(folder)
    received = numbers(folder.recordings, metas)
    assert np.array_equal(received, np.arange(received[0], received[0] + RATE // 2))
    assert [(meta.part, meta.gain) for meta in metas] == [(0, 7.0), (1, 7.0), (2, 7.0)]


def test_clock_gives_a_loss_between_two_files_to_the_first() -> None:
    pace = Pace(1000)
    for tenth in range(80):
        pace.add(100, 0.1 * tenth + (0.5 if tenth >= 20 else 0))
    assert pace.between(0, 2000) == (500, ((2000, 500),))
    assert pace.between(2000, 4050) == (0, ())
    assert pace.finish() == (0, ())


def test_clock_keeps_small_losses_of_a_later_file_out_of_the_first() -> None:
    pace = Pace(1000)
    for tenth in range(1200):
        # After a minute, each block comes 10 ms later still: too little to place, but it adds up.
        pace.add(100, 0.1 * tenth + 0.01 * max(0, tenth - 600))
    assert pace.between(0, 60_000) == (0, ())
    dropped, gaps = pace.between(60_000, 120_000)
    assert dropped == pytest.approx(5900, abs=150) and not gaps


def test_join_keeps_samples_that_the_analysis_stored_in_8_bits(
    run: Callable[..., Folder], tmp_path: Path
) -> None:
    folder = run(Synthetic(), 1_000_000, 0.3, 0.1, gain=0)
    metas = saved(folder)
    for meta, noise in zip(metas, (1.0, 4.0, 2.0), strict=True):
        archive(folder.recordings, meta, noise, lossless=False)
    expected = []
    for meta in saved(folder):
        with Reader(folder.recordings, meta) as reader:
            expected.append(reader.read(0, meta.samples))
    assert main(["join", str(folder.recordings), "--out", str(tmp_path / "whole")]) == 0
    (path,) = (tmp_path / "whole").glob("*.sigmf-meta")
    with Reader(path.parent, read_meta(path)) as reader:
        joined = reader.read(0, reader.meta.samples)
    assert np.allclose(joined, np.concatenate(expected), atol=1 / 32768)


def test_join_refuses_files_with_a_break(run: Callable[..., Folder], tmp_path: Path) -> None:
    folder = run(Synthetic(), 1_000_000, 0.1, 0.1, gain=0)
    assert main(["join", str(folder.recordings), "--out", str(tmp_path / "whole")]) == 1
    assert not (tmp_path / "whole").exists()
