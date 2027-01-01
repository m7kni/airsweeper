"""Check the IQ seen by readers against the interval ledger and original replay."""

import hashlib
import threading
from dataclasses import asdict

import numpy as np
import pytest

from airsweeper.harvest import decode, events, parse, slices
from tests.test_harvest_replay_rate import CENTRE, GEN2_FACTS, WIDTH, _args, _direct, _gen2, _replay


def _unexpected_quantisation(channel):
    pytest.fail("zero-cache scan quantised IQ")


def test_zero_cache_replays_reader_samples(tmp_path, monkeypatch):
    path, _, _ = _gen2(tmp_path)
    reader = "gen2-query"
    seen = []
    observe = decode.signalling.observation

    def capture(meta, channel, name, history):
        seen.append(channel.iq.copy())
        return observe(meta, channel, name, history)

    monkeypatch.setattr(decode.signalling, "observation", capture)
    monkeypatch.setattr(slices, "quantise", _unexpected_quantisation)
    work, direct = _direct(tmp_path, path, reader, WIDTH)
    replay = _replay(work, reader, WIDTH, _args(reader, "original"))
    assert replay.output == direct.output
    assert direct.output[0][1]["facts"] == GEN2_FACTS
    fresh, restored = seen
    np.testing.assert_array_equal(restored, fresh)
    (cut,) = direct.cuts
    assert cut["index_only"] and cut["name"] == hashlib.sha256(fresh.tobytes()).hexdigest()
    assert not list(tmp_path.rglob("intervals/*"))


def test_zero_cache_reports_failed_reader_without_losing_observer(tmp_path, monkeypatch):
    path, meta, _ = _gen2(tmp_path)
    plan = parse([f"{CENTRE}:{WIDTH}:{name}" for name in ("gen2-query", "observe")])
    work = decode.Work(path, meta, plan, 0, False, tmp_path, True)

    def fail(meta, channel, name, history):
        raise OSError("synthetic failure")

    monkeypatch.setattr(decode.signalling, "observation", fail)
    rows, errors, *_ = decode.scan(work, None)
    assert {request.decoder: error for request, error in errors.items()} == {
        "gen2-query": "OSError"
    }
    (((request, _), result),) = rows.items()
    assert request.decoder == "observe"
    (cut,) = result.cuts
    assert cut["index_only"] and cut["unquantised"]


def test_markerless_recut_matches_cached_iq(tmp_path):
    path, meta, _ = _gen2(tmp_path)
    _, cached = _direct(tmp_path, path, "gen2-query", WIDTH, cache=True)
    (cut,) = cached.cuts
    expected = slices.load(tmp_path, cut)
    old = dict(cut, input_meta=asdict(meta), index_only=True)
    del old["sigmf"]
    np.testing.assert_array_equal(slices.recut(path, old).iq, expected)


def test_zero_cache_in_early_workers(tmp_path, monkeypatch):
    path, meta, _ = _gen2(tmp_path)
    plan = parse([f"{CENTRE + offset}:60000:{events.SENSOR}" for offset in (-100_000, 100_000)])
    work = decode.Work(path, meta, plan, 0, False, tmp_path, True)
    seen = []

    def packets(meta, channel, name, retain, **kwargs):
        seen.append((channel.candidate.centre_hz, threading.current_thread()))
        return [], None

    monkeypatch.setenv("AIRSWEEPER_SENSOR_WORKERS", "2")
    monkeypatch.setattr(events, "packets", packets)
    monkeypatch.setattr(slices, "quantise", _unexpected_quantisation)
    _, errors, *_ = decode.scan(work, None)
    assert not errors
    assert sorted(hz for hz, _ in seen) == [CENTRE - 100_000, CENTRE + 100_000]
    assert all(thread is not threading.current_thread() for _, thread in seen)
