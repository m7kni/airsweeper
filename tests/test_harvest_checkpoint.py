"""Check sample identity through the durable harvest journal."""

import hashlib
import json
import sqlite3
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import closing
from threading import Barrier, Event
from types import SimpleNamespace

import numpy as np
import pytest

from airsweeper import listen_sensors
from airsweeper.channel import Channel
from airsweeper.harvest import checkpoint, decode, parse
from airsweeper.model import Candidate, Span
from airsweeper.synth.scene import mix, write_scene


@pytest.fixture
def bank(tmp_path):
    centre, rate = 200_000_000, 480_000
    iq = mix([], centre, rate, 0.2, np.random.default_rng(7))
    meta = write_scene(tmp_path, "bank", iq, centre, rate)
    plan = parse([f"{centre + i}:60000:packet-sensor-rtl433" for i in (-100_000, 100_000)])
    return decode.Work(
        tmp_path / "bank.sigmf-meta", meta, plan, 0, False, tmp_path, True, checkpoint=True
    )


@pytest.mark.parametrize("workers", [1, 2])
def test_shared_samples_are_hashed_once_when_resuming(bank, monkeypatch, workers):
    updates = []

    class Hash:
        def __init__(self, initial):
            self.digest = hashlib.sha256(initial)
            self.sizes = []

        def update(self, sample_bytes):
            self.sizes.append(sample_bytes.nbytes)
            self.digest.update(sample_bytes)

        def hexdigest(self):
            if self.sizes:
                updates.append(self.sizes)
            return self.digest.hexdigest()

    sizes = []

    def packet(iq, rate, model):
        sizes.append(iq.nbytes)
        yield 0.01, "CRC", {"value": 123}

    monkeypatch.setenv("AIRSWEEPER_SENSOR_WORKERS", str(workers))
    monkeypatch.setattr(checkpoint, "hashlib", SimpleNamespace(sha256=Hash))
    monkeypatch.setattr(listen_sensors, "external", packet)
    before = decode.scan(bank, None)
    rows, errors, *_ = before
    assert not errors
    assert [row.output[0][1]["decoded"] for row in rows.values()] == [
        {"value": 123},
        {"value": 123},
    ]
    assert len(sizes) == 2

    def unexpected_read(*args):
        pytest.fail("packet reader ran on a checkpoint hit")

    monkeypatch.setattr(listen_sensors, "external", unexpected_read)
    assert decode.scan(bank, None) == before
    assert sorted(updates) == sorted([[size] for size in sizes] * 2), (
        "no-lookahead IQ must be hashed once per window"
    )


def test_sample_identity_separates_core_guard_and_shared_context(bank):
    centre, rate = bank.meta.centre_hz, bank.meta.rate_hz
    times = (Span(0, 0.02),)
    candidate = Candidate(-1, centre - 30_000, centre + 30_000, centre, 0, 0, 0, times)
    samples = mix([], centre, rate, 0.04, np.random.default_rng(11))
    core = Channel(candidate, rate, samples[: samples.size // 2].copy(), times, 1)
    extra = Channel(candidate, rate, samples, (Span(0, 0.04),), 1)
    copy = Channel(candidate, rate, core.iq.copy(), times, 1)
    alias = Channel(candidate, rate, core.iq, times, 1)
    mode = ("packet", "packet-sensor-rtl433", True)

    def read(value, context=None):
        answer = ([("observations", {"decoded": {"value": value}})], None)
        assert checkpoint.capture(core, mode, lambda: answer, extra=context) == answer

    with checkpoint.staging(bank):
        read(1)
        # A distinct copy also stands in for the old shared-buffer key.
        read(2, copy)
        read(3, alias)
        read(4, extra)
        extra.iq[-1] *= -1
        read(5, extra)
        core.iq[0] *= -1
        read(6, extra)


def test_checkpoint_workers_wait_for_existing_writer(bank):
    centre, rate = bank.meta.centre_hz, bank.meta.rate_hz
    times = (Span(0, 0.02),)
    candidate = Candidate(-1, centre - 30_000, centre + 30_000, centre, 0, 0, 0, times)
    samples = mix([], centre, rate, 0.02, np.random.default_rng(11))
    channel = Channel(candidate, rate, samples, times, 1)
    batches = {value: ([("observations", {"decoded": {"value": value}})], None) for value in (1, 2)}
    ready = Barrier(len(batches) + 1, timeout=15)

    def capture(value):
        def read():
            ready.wait()
            return batches[value]

        return checkpoint.capture(channel, ("packet", value), read)

    with checkpoint.staging(bank) as stage, ThreadPoolExecutor(len(batches)) as pool:
        with closing(sqlite3.connect(stage / "windows.db")) as writer, writer:
            writer.execute("BEGIN IMMEDIATE")
            futures = {value: checkpoint.submit(pool, capture, value) for value in batches}
            ready.wait()
            # Keep the write lock beyond the old SQLite default, or release it
            # early if a worker has already failed.
            wait(futures.values(), timeout=7, return_when=FIRST_COMPLETED)
        assert {value: result.result(timeout=15) for value, result in futures.items()} == batches

    def unexpected_read():
        pytest.fail("committed checkpoint batch was not replayed")

    with checkpoint.staging(bank):
        for value, batch in batches.items():
            assert checkpoint.capture(channel, ("packet", value), unexpected_read) == batch


def _checkpoint_channel(bank):
    centre, rate = bank.meta.centre_hz, bank.meta.rate_hz
    times = (Span(0, 0.02),)
    candidate = Candidate(-1, centre - 30_000, centre + 30_000, centre, 0, 0, 0, times)
    samples = mix([], centre, rate, 0.02, np.random.default_rng(11))
    return Channel(candidate, rate, samples, times, 1)


def test_checkpoint_workers_serialize_commits(bank, monkeypatch):
    channel = _checkpoint_channel(bank)
    batches = {value: ([("observations", {"decoded": {"value": value}})], None) for value in (1, 2)}
    decoding = Barrier(2, timeout=15)
    first_committing, second_decoded, second_done = Event(), Event(), Event()
    connect = sqlite3.connect

    class HeldCommit(sqlite3.Connection):
        def __exit__(self, *exc):
            if not first_committing.is_set() and self.in_transaction and exc[0] is None:
                first_committing.set()
                assert second_decoded.wait(15)
                # Give a writer without the local lock time to hit the real SQLite lock.
                second_done.wait(3)
            return super().__exit__(*exc)

    def connect_without_busy_wait(*args, **kwargs):
        db = connect(*args, **kwargs, factory=HeldCommit)
        db.execute("pragma busy_timeout=0")
        return db

    monkeypatch.setattr(sqlite3, "connect", connect_without_busy_wait)

    def capture(value):
        def read():
            decoding.wait()
            if value == 2:
                assert first_committing.wait(15)
                second_decoded.set()
            return batches[value]

        try:
            return checkpoint.capture(channel, ("packet", value), read)
        finally:
            if value == 2:
                second_done.set()

    # Separate staging contexts for the same file must share the write lock.
    with checkpoint.staging(bank), ThreadPoolExecutor(2) as pool:
        first = checkpoint.submit(pool, capture, 1)
        with checkpoint.staging(bank):
            second = checkpoint.submit(pool, capture, 2)
            assert first.result(timeout=25) == batches[1]
            assert second.result(timeout=25) == batches[2]

    def unexpected_read():
        pytest.fail("committed checkpoint batch was not replayed")

    with checkpoint.staging(bank):
        for value, batch in batches.items():
            assert checkpoint.capture(channel, ("packet", value), unexpected_read) == batch


def test_checkpoint_replays_previous_journal(bank):
    channel = _checkpoint_channel(bank)
    mode = ("packet", "packet-sensor-rtl433", True)
    batch = ([("observations", {"decoded": {"value": 37}})], (2, 1))
    root = checkpoint.path(bank)
    root.mkdir(parents=True)
    # Seed the previous journal format directly, without the current checkpoint writer.
    identity = (bank.meta.centre_hz, 60_000, bank.meta.rate_hz, channel.times, mode)
    key = hashlib.sha256(repr(identity).encode() + channel.iq.tobytes()).hexdigest()
    with closing(sqlite3.connect(root / "windows.db")) as db, db:
        db.execute("pragma journal_mode=wal")
        db.execute("create table batches(key text primary key, result text) without rowid")
        db.execute("insert into batches values (?, ?)", (key, json.dumps((batch, []))))

    def unexpected_read():
        pytest.fail("previous checkpoint batch was not replayed")

    with checkpoint.staging(bank):
        assert checkpoint.capture(channel, mode, unexpected_read) == batch
