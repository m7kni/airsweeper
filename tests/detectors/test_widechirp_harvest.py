"""Frame measurements through the harvest bank and the stored message ledger."""

import json

import numpy as np
import pytest
from scipy.signal import resample_poly

from airsweeper.harvest import decode, parse, store, stream
from airsweeper.synth.scene import write_scene
from airsweeper.synth.widechirp import packet

RATE = 2_250_000
CENTRE = 867_800_000
GRID = tuple(range(867_100_000, 868_500_001, 200_000))


def _harvest(tmp_path, frames, centres, *, distinct=False):
    seconds = max((start for start, _, _ in frames), default=0) + 0.075
    rng = np.random.default_rng(717)
    iq = (
        rng.standard_normal((round(seconds * RATE), 2), dtype=np.float32).view("c8").ravel() * 0.001
    )
    for index, (start, hz, length) in enumerate(frames):
        first = index if distinct else 0
        signal = resample_poly(packet(list(range(first, first + length))), 3, 1)
        at = round(start * RATE)
        tone = np.exp(2j * np.pi * (hz - CENTRE) * np.arange(signal.size) / RATE)
        iq[at : at + signal.size] += 0.25 * signal * tone
    write_scene(tmp_path, "grid", iq, CENTRE, RATE)
    requests = parse([f"{hz}:375000:widechirp" for hz in centres])
    with store.connect(tmp_path, {}) as (db, run):
        work = store.claim(
            db, tmp_path / "grid.sigmf-meta", requests, 0, False, False, tmp_path, True, False
        )
        assert work
        result = decode.scan(work, None)
        assert not result[1]
        store.finish(db, run, work, *result)
        rows = db.execute(
            "SELECT frequency_hz, sample_offset, fields, passed, raw, text FROM messages ORDER BY sample_offset"
        ).fetchall()
        assert all(passed and raw is None and text is None for _, _, _, passed, raw, text in rows)
        return [(hz, at / RATE, json.loads(fields)) for hz, at, fields, *_ in rows]


def _check(rows, frames, owners):
    assert [hz for hz, _, _ in rows] == owners
    for (_, at, fields), (start, hz, length) in zip(rows, frames, strict=True):
        assert at == pytest.approx(start, abs=0.00001)
        assert fields["timing"] == "measurement"
        assert fields["measured_frequency_hz"] == pytest.approx(hz, abs=250)
        assert fields["duration_s"] == pytest.approx(len(packet(list(range(length)))) / 750_000)
        assert fields["decoded"]["payload_bytes"] == length
        assert fields["decoded"]["checks_passed"]


@pytest.mark.parametrize("offset", [0, 100_000])
def test_grid(tmp_path, monkeypatch, offset):
    # Split adjacent requests into separate passes and select them in reverse order.
    monkeypatch.setattr(stream, "PASS_RATE", 750_000)
    owners = list(GRID[:-1] if offset else GRID)
    frames = [(0.05 * (i + 1), hz + offset, 57 if i % 2 else 16) for i, hz in enumerate(owners)]
    _check(_harvest(tmp_path, frames, reversed(GRID)), frames, owners)


def test_neighbouring_requests(tmp_path):
    hz = GRID[2]
    frames = [(0.02, hz + 100_000, 16), (0.08, hz + 106_000, 16), (0.14, hz + 94_000, 57)]
    _check(_harvest(tmp_path, frames, GRID[2:4]), frames, [hz, hz + 200_000, hz])


def test_simultaneous_neighbours(tmp_path):
    # Equal onsets and durations leave only the measured carriers to separate the frames.
    centres = list(GRID[2:4])
    frames = [(0.02, hz, 16) for hz in centres]
    rows = _harvest(tmp_path, frames, centres, distinct=True)
    _check(sorted(rows, key=lambda row: row[0]), frames, centres)


def test_lone_request(tmp_path):
    hz = GRID[3]
    frames = [(0.02, hz, 16), (0.24, hz - 100_000, 57), (0.31, hz + 6000, 16)]
    _check(_harvest(tmp_path, frames, [hz]), frames, [hz] * 3)


def test_overlapping_windows(tmp_path):
    hz = GRID[4]
    frames = [(1.76, hz, 16), (1.99, hz, 57), (2.05, hz, 16)]
    _check(_harvest(tmp_path, frames, [hz]), frames, [hz] * 3)


def test_partial_preamble_at_overlap(tmp_path):
    # The second cut can still check the frame when its first chirp is clipped.
    hz = GRID[2]
    frames = [(1.4998, hz, 16), (2.01, hz, 16)]
    _check(_harvest(tmp_path, frames, [hz]), frames, [hz] * 2)


def test_noise(tmp_path):
    assert _harvest(tmp_path, [], GRID) == []
