"""Compare the two channel banks on the same invented samples."""

import tracemalloc

import numpy as np
import pytest

from airsweeper.harvest import decode, parse, stream
from airsweeper.harvest.stream import Tuning, windows
from airsweeper.sigmf import Meta, RecordingError
from airsweeper.synth import generators
from airsweeper.synth.base import fm
from airsweeper.synth.scene import Placement
from tests.helpers import record

CENTRE = 200_000_000


def test_borrowed_chunk_is_not_copied_whole(tmp_path):
    # One large borrowed chunk. Only one four-second window at 100 kS/s is due.
    block = np.broadcast_to(fm(np.array([0.0]), 500_000), 5_000_000)
    meta = Meta("test", "cf32_le", 500_000, CENTRE, block.size, "", "test")
    frames = windows(tmp_path, meta, {Tuning(CENTRE, 40_000)}, blocks=iter([block]))
    tracemalloc.start()
    try:
        _, _, cut, stop = next(frames)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
        del frames
    assert stop == 2_000_000 and cut.iq.size == 400_000
    assert peak < block.nbytes, "bank copied a whole borrowed input chunk"


@pytest.mark.parametrize("extra", [0, 1, 11_999, 20_001])
def test_windows_are_identical_across_boundaries(tmp_path, monkeypatch, extra):
    rate = 200_000
    iq = fm(np.full(4 * rate + extra, -31_013.0), rate)
    meta = Meta("test", "cf32_le", rate, CENTRE, iq.size, "", "test")
    tunes = {
        Tuning(CENTRE + hz, width)
        for hz, width in [(-31_013, 15_000), (0, 60_000), (80_000, 15_000)]
    }
    minimum = {Tuning(CENTRE + 80_000, 15_000): 100_000}

    def collect():
        seen = []
        chunks = np.split(iq, [1, 19_999, 20_000, 21_999, 22_000, 400_000])
        frames = list(
            windows(tmp_path, meta, tunes, blocks=iter(chunks), minimum=minimum, on_iq=seen.append)
        )
        assert all(not part.flags.writeable for part in seen)
        np.testing.assert_array_equal(np.concatenate(seen), iq)
        return frames

    with monkeypatch.context() as fallback:
        fallback.setattr(stream, "_plan", lambda *_: None)
        before = collect()
    after = collect()
    assert before and after[-1][-1] == iq.size
    for (m, t, a, stop), (minute, tune, b, end) in zip(before, after, strict=True):
        assert (minute, tune, end) == (m, t, stop)
        np.testing.assert_array_equal(b.iq, a.iq)
        assert (b.rate_hz, b.times, b.candidate) == (a.rate_hz, a.times, a.candidate)
        assert (b.noise_power, b.noise_density) == (a.noise_power, a.noise_density)


def test_wide_batch_preserves_even_quiet_channel_measurements(tmp_path, monkeypatch):
    rate = 10_000_000
    iq = fm(np.full(100_000, 50_000.0), rate)
    meta = Meta("test", "cf32_le", rate, CENTRE, 2_000_000, "", "test")
    tunes = {Tuning(CENTRE + hz, 15_000) for hz in range(-800_000, 800_000, 50_000)}

    def collect():
        return list(windows(tmp_path, meta, tunes, blocks=iter([iq] * 20)))

    with monkeypatch.context() as fallback:
        fallback.setattr(stream, "_plan", lambda *_: None)
        before = collect()
    for (_, _, a, _), (_, _, b, _) in zip(before, collect(), strict=True):
        np.testing.assert_array_equal(b.iq, a.iq)
        assert b.candidate == a.candidate


def test_scan_keeps_checked_pages_and_observations(tmp_path, monkeypatch):
    hz = CENTRE + 31_000
    meta, reader = record(
        tmp_path,
        [Placement(generators()["pocsag"], hz, 24)],
        seconds=3,
        centre_hz=CENTRE,
        rate_hz=200_000,
    )
    reader.close()
    path = (tmp_path / meta.file).with_suffix(".sigmf-meta")
    plan = parse([f"{hz}:15000:packet-pocsag", f"{hz}:15000:observe"])
    work = decode.Work(path, meta, plan, 0, False, tmp_path, True)
    with monkeypatch.context() as fallback:
        fallback.setattr(stream, "_plan", lambda *_: None)
        before, errors, _, digest = decode.scan(work, None)
    assert not errors and before and digest
    assert any(r.checked_words for r in before.values())
    assert {"observations", "messages"} <= {kind for r in before.values() for kind, _ in r.output}
    after, errors, _, actual = decode.scan(work, None)
    assert not errors and actual == digest
    assert after == before


def test_circular_cut_outside_input_keeps_its_samples(tmp_path):
    rate = 200_000
    iq = fm(np.full(42_000, -98_000.0), rate)
    meta = Meta("test", "cf32_le", rate, CENTRE, iq.size, "", "test")
    tune = Tuning(CENTRE + 102_000, 15_000)
    [(_, _, channel, stop)] = windows(tmp_path, meta, {tune}, blocks=iter([iq]))
    assert channel.centre_hz == tune.centre and stop == iq.size
    np.testing.assert_allclose(channel.iq[100:-100], iq[0], atol=1e-4)


def test_read_failure_does_not_flush_an_incomplete_cut(tmp_path):
    meta = Meta("test", "cf32_le", 200_000, CENTRE, 100_000, "", "test")

    def broken():
        yield fm(np.full(40_000, 1000.0), 200_000)
        raise RecordingError("short recording")

    with pytest.raises(RecordingError, match="short recording"):
        next(windows(tmp_path, meta, {Tuning(CENTRE, 15_000)}, blocks=broken()))
