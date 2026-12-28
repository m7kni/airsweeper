"""Invented carriers only, no speech or calls."""

from dataclasses import asdict, replace

import numpy as np
import pytest
from scipy import signal

from airsweeper.harvest import decode, events, parse
from airsweeper.harvest.bursts import BurstPass
from airsweeper.synth.base import fm
from airsweeper.synth.scene import write_scene

CENTRE = 200_000_000
HZ = CENTRE + 30_000
RATE = 200_000
COUNT = 27_143


def _work(folder, width=15_000):
    iq = fm(np.full(COUNT, 31_000.0), RATE)
    meta = write_scene(folder, "tone", iq, CENTRE, RATE)
    plan = parse([f"{HZ}:{width}:listen-nfm", f"{HZ}:{width}:observe"])
    return decode.Work(folder / "tone.sigmf-meta", meta, plan, 0, False, folder, True)


def _cut(work, rate):
    tune = work.requests[0].tuning
    [(_, actual, channel, stop)] = decode.source(work, {tune}, None, None)
    assert actual == tune and stop == COUNT
    assert channel.rate_hz == rate
    assert channel.iq.size == round(COUNT * rate / RATE)
    assert channel.times[0].start == 0
    assert abs(channel.times[0].stop - COUNT / RATE) <= 0.5 / rate
    middle = channel.iq[100:-100]
    hz = np.angle(np.vdot(middle[:-1], middle[1:])) * rate / (2 * np.pi)
    assert hz == pytest.approx(1000, abs=0.1)
    return channel


@pytest.mark.parametrize("width", [12_500, 15_000])
def test_native_scan_and_recut(tmp_path, width):
    work = _work(tmp_path, width)
    rows, errors, _, digest = decode.scan(work, None)
    assert not errors and digest
    [cut] = rows[work.requests[1], 0].cuts
    assert cut["rate"] == 48_000
    assert cut["stop"] == COUNT / RATE
    assert decode.channel_passes(work.requests, RATE) == [{work.requests[0].tuning: 48_000}]
    packed = dict(cut, source_path=str(work.path), input_meta=asdict(work.meta))
    replay = replace(work, saved=(packed,))
    original = _cut(work, 48_000)
    restored = _cut(replay, 48_000)
    np.testing.assert_allclose(restored.iq, original.iq, atol=5e-5)
    restored_rows, errors, _, _ = decode.scan(replay, None)
    assert not errors
    for request in work.requests:
        assert restored_rows[request, 0].output == rows[request, 0].output


def test_native_scan_retries_on_cpu(tmp_path):
    work = _work(tmp_path)
    expected = decode.scan(work, None)
    progress = []

    def unavailable():
        progress.append("failed")
        raise RuntimeError("accelerator unavailable")

    observer = BurstPass(lambda path, meta, batch, stop: progress.append(stop), backend=unavailable)
    actual = decode.scan(replace(work, observer=observer, checkpoint=True), None)
    assert progress[0] == "failed" and progress[-1] == COUNT
    assert actual == expected
    assert not actual[1]
    assert actual[0][work.requests[1], 0].cuts[0]["rate"] == 48_000


@pytest.mark.parametrize("rate,width", [(48_000, 15_000), (50_000, 15_000), (25_000, 12_500)])
def test_manifest_clock_and_reader_conversion(tmp_path, monkeypatch, rate, width):
    work = _work(tmp_path, width)
    packed = {
        "name": "a" * 64,
        "start": 0,
        "stop": COUNT / RATE,
        "rate": rate,
        "noise": 1e-6,
        "hz": HZ,
        "width": width,
        "peak": 20,
        "mean": 10,
        "source_path": str(work.path),
        "input_meta": asdict(work.meta),
    }
    conversions = []
    resample = signal.resample_poly

    def track(x, up, down, *args, **kwargs):
        if np.iscomplexobj(x):
            conversions.append((up, down))
        return resample(x, up, down, *args, **kwargs)

    monkeypatch.setattr(signal, "resample_poly", track)
    channel = _cut(replace(work, saved=(packed,)), rate)
    assert not list(events.voice(work.meta, channel, "nfm", tmp_path, work.path))
    assert conversions == {48_000: [], 50_000: [(24, 25)], 25_000: [(48, 25)]}[rate]


def test_shared_tuning_respects_other_readers_and_input_limits():
    voice, packet = parse([f"{HZ}:15000:listen-am", f"{HZ}:15000:packet-ramses2"])
    for pair in ((voice, packet), (packet, voice)):
        assert decode.channel_passes(pair, 500_000) == [{voice.tuning: 250_000}]
    assert decode.channel_passes((voice,), 40_000) == [{voice.tuning: 40_000}]
    [wide] = parse([f"{HZ}:30000:listen-nfm"])
    assert decode.channel_passes((wide,), RATE) == [{wide.tuning: 100_000}]
