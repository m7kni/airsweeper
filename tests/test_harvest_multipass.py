"""Busy invented recordings still make one plan entry and one complete harvest."""

import hashlib
import json
import os
import sqlite3
import subprocess
import sys
from contextlib import closing, contextmanager
from dataclasses import replace

import numpy as np
import pytest

from airsweeper import cli
from airsweeper.harvest import bundles, decode, parse, recording, store, stream
from airsweeper.harvest.bursts import BurstPass
from airsweeper.sigmf import RecordingError
from airsweeper.synth import generators
from airsweeper.synth.scene import Placement, mix, write_scene

CENTRE = 200_000_000


def test_channel_too_wide_is_named(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(stream, "HARD_RATE", 100_000)
    iq = mix([], CENTRE, 200_000, 0.5, np.random.default_rng(4))
    write_scene(tmp_path, "wide", iq, CENTRE, 200_000)
    channel = ["--channel", f"{CENTRE}:90000:observe"]
    assert cli.main(["cluster-plan", str(tmp_path), *channel]) != 0
    assert f"{CENTRE}:90000 needs 200000 S/s" in capsys.readouterr().err
    args = ["harvest", "--data", str(tmp_path / "out"), "--retain", str(tmp_path)]
    assert cli.main([*args, *channel]) != 0
    assert f"{CENTRE}:90000 needs 200000 S/s" in capsys.readouterr().err


def test_split_preserves_results_and_replay_fingerprints(tmp_path, monkeypatch):
    page = Placement(generators()["pocsag"], CENTRE + 31000, 28)
    iq = mix([page], CENTRE, 192000, 4, np.random.default_rng(1))
    meta = write_scene(tmp_path, "page", iq, CENTRE, 192000)
    requests = parse(
        [
            f"{CENTRE + 31000}:15000:pocsag",
            f"{CENTRE + 31000}:15000:observe",
            f"{CENTRE - 31000}:40000:observe",
            f"{CENTRE}:40000:observe",
        ]
    )
    seen = []
    feeds = []
    read = stream.sequential_blocks

    def watch(folder, meta, size, on_bytes, on_disk, **options):
        feeds.append((on_bytes is not None, on_disk is not None))
        yield from read(folder, meta, size, on_bytes, on_disk, **options)

    monkeypatch.setattr(stream, "sequential_blocks", watch)

    @contextmanager
    def observer(path, meta):
        yield lambda block: seen.append(block.size)

    work = decode.Work(
        tmp_path / "page.sigmf-meta",
        meta,
        requests,
        0,
        False,
        tmp_path,
        True,
        observer=observer,
        raise_scan_errors=True,
    )

    def harvest(limit):
        monkeypatch.setattr(stream, "PASS_RATE", limit)
        seen.clear()
        feeds.clear()
        rows, errors, seconds, digest = decode.scan(work, None)
        assert sum(seen) == meta.samples
        assert not errors and seconds == 4 and digest
        assert set(rows) == {(req, 0) for req in requests}
        assert rows[requests[0], 0].protocol == "pocsag"
        keys = {req: store.fingerprint(rows[req, 0].cuts, req.decoder) for req in requests}
        return rows, digest, keys

    single = harvest(250000)
    assert feeds == [(True, True)]
    assert harvest(100000) == single
    assert feeds == [(True, True), (False, True), (False, True)]


def test_busy_narrow_windows_stay_together(tmp_path, monkeypatch):
    iq = mix([], CENTRE, 192000, 4.2, np.random.default_rng(9))
    meta = write_scene(tmp_path, "bank", iq, CENTRE, 192000)
    path = tmp_path / "bank.sigmf-meta"
    # At 1.05 MS/s the narrow group must use four-second windows, not sixty.
    narrow = {stream.Tuning(CENTRE + i * 5000, 15000) for i in range(-10, 11)}
    tunes = narrow | {stream.Tuning(CENTRE, 40000)}

    def cuts(limit):
        monkeypatch.setattr(stream, "PASS_RATE", limit)
        return sorted(
            (tune, stop, channel.times[0].start, hashlib.sha256(channel.iq).digest())
            for _, tune, channel, stop in stream.windows(path, meta, tunes)
        )

    single = cuts(1_150_000)
    split = cuts(1_050_000)
    assert split == single
    assert {t for t, end, _, _ in split if end == 4 * meta.rate_hz} == tunes
    assert {t for t, _, start, _ in split if start == 3.5} == tunes


def test_large_tuning_runs_alone_and_narrow_tail_stays_busy(monkeypatch):
    monkeypatch.setattr(stream, "PASS_RATE", 1_000_000)
    narrow = {stream.Tuning(CENTRE + i * 5000, 15000) for i in range(-10, 11)}
    wide = stream.Tuning(CENTRE, 1_100_000)
    groups = stream.passes(narrow | {wide}, 4_000_000, {})
    assert groups == [{wide: 2_400_000}, dict.fromkeys(narrow, 50_000)]


def test_pass_cap_counts_shared_tunings_once(monkeypatch):
    monkeypatch.setattr(stream, "PASS_RATE", 2_500_000)
    requests = parse(
        [
            f"{CENTRE}:15000:observe",
            f"{CENTRE}:15000:gen2-query",
            f"{CENTRE + 100000}:40000:observe",
            f"{CENTRE - 100000}:40000:observe",
        ]
    )
    groups = decode.channel_passes(requests, 4_000_000)
    assert sorted(sum(group.values()) for group in groups) == [100_000, 2_500_000]
    assert sorted(tune for group in groups for tune in group) == sorted(
        {r.tuning for r in requests}
    )


def test_later_pass_crash_resumes_without_reading_finished_banks(tmp_path, monkeypatch):
    iq = mix([], CENTRE, 192000, 0.4, np.random.default_rng(4))
    write_scene(tmp_path, "resume", iq, CENTRE, 192000)
    centres = [CENTRE + i * 10000 for i in range(4)]
    entry = {
        "metadata": str(tmp_path / "resume.sigmf-meta"),
        "channels": [f"{hz}:40000:observe" for hz in centres],
    }
    # Exit with a live SQLite journal, midway through the third of four passes.
    crash = """
import json, os, sys
from pathlib import Path
from airsweeper.harvest import recording, stream
root = Path(sys.argv[1])
stream.PASS_RATE = 100000
read = stream.sequential_blocks
started = 0

def interrupt(*args, **kwargs):
    global started
    started += 1
    for block in read(*args, **kwargs):
        yield block
        if started == 3:
            os._exit(37)

stream.sequential_blocks = interrupt
recording.record({'release':'synthetic'}, json.loads(sys.argv[2]), root/'first', root/'target',
                 journal=root/'journal')
"""
    run = subprocess.run(
        [sys.executable, "-c", crash, str(tmp_path), json.dumps(entry)], check=False, timeout=60
    )
    assert run.returncode == 37
    monkeypatch.setattr(stream, "PASS_RATE", 100000)
    read = stream.sequential_blocks
    samples = []

    def count(*args, **kwargs):
        for block in read(*args, **kwargs):
            samples.append(block.size)
            yield block

    monkeypatch.setattr(stream, "sequential_blocks", count)
    for attempt in ("retry", "after-decode"):
        result = tmp_path / attempt
        recording.record(
            {"release": "synthetic"},
            entry,
            result,
            tmp_path / "target",
            journal=tmp_path / "journal",
        )
        assert sum(samples) == 2 * iq.size, "a completed pass read the recording again"
        with bundles.immutable(result / "harvest.db") as db:
            assert db.execute("select hz,visits from harvest order by hz").fetchall() == [
                (hz, 1) for hz in centres
            ]
            assert db.execute("select distinct hz from intervals order by hz").fetchall() == [
                (hz,) for hz in centres
            ]


@pytest.mark.parametrize("indices", [(0, 1), (0, 1, 1, 2)])
def test_incomplete_or_repeated_pass_cannot_publish(tmp_path, monkeypatch, indices):
    iq = mix([], CENTRE, 192000, 0.1, np.random.default_rng(11))
    meta = write_scene(tmp_path, "coverage", iq, CENTRE, 192000)
    requests = parse([f"{CENTRE + i}:40000:observe" for i in (0, 10000, 20000)])
    groups = [{requests[i].tuning: 100000} for i in indices]
    monkeypatch.setattr(decode, "channel_passes", lambda requests, rate: groups)
    work = decode.Work(tmp_path / "coverage.sigmf-meta", meta, requests, 0, False, tmp_path, True)
    with pytest.raises(RecordingError, match="missing or repeated tuning"):
        decode.scan(work, None)


def test_failed_accelerator_discards_its_batches_and_restarts_on_cpu(tmp_path, monkeypatch):
    iq = mix([], CENTRE, 192000, 2.4, np.random.default_rng(17))
    meta = write_scene(tmp_path, "observer", iq, CENTRE, 192000)
    channels = parse([f"{CENTRE + i}:40000:observe" for i in (0, 20000)])
    path = tmp_path / "observer.sigmf-meta"
    work = decode.Work(path, meta, channels, 0, False, tmp_path, True)
    batches = []

    class Accelerator:
        calls = 0
        asnumpy = staticmethod(np.asarray)

        def __getattr__(self, name):
            return getattr(np, name)

        def asarray(self, block):
            self.calls += 1
            if self.calls == 2:
                raise RuntimeError("accelerator stopped")
            return np.asarray(block)

    def collect(path, meta, batch, stop):
        batches.append((batch.tolist(), stop))

    monkeypatch.setattr(stream, "PASS_RATE", 100000)
    expected = decode.scan(replace(work, observer=BurstPass(collect)), None)
    cpu = batches.copy()
    assert len(cpu) > 1 and cpu[-1][1] == iq.size
    batches.clear()
    accelerated = BurstPass(collect, backend=lambda: np)
    assert decode.scan(replace(work, observer=accelerated), None) == expected
    assert batches == cpu
    batches.clear()
    accelerator = Accelerator()
    observer = BurstPass(collect, backend=lambda: accelerator)
    actual = decode.scan(replace(work, observer=observer, checkpoint=True), None)
    assert accelerator.calls == 2
    assert batches == cpu
    assert actual == expected


def test_missing_wide_reader_keeps_narrow_result_and_replay(tmp_path, monkeypatch):
    # A 16 MS/s output fills the first bank. No LeanDVB is installed on the test path.
    hz = 437_000_000
    iq = mix([], hz, 16_000_000, 0.12, np.random.default_rng(17))
    write_scene(tmp_path, "tv", iq, hz, 16_000_000)
    monkeypatch.setenv("PATH", str(tmp_path))
    dest = tmp_path / "result"
    base = ["harvest", "--data", str(dest), "--retain", str(tmp_path / "tv.sigmf-meta")]
    wide = ["--channel", f"{hz}:1500000:listen-datv-dvbs-125:detector"]
    narrow = ["--channel", f"{hz + 2_000_000}:15000:observe"]
    assert cli.main([*base, *wide, *narrow, "--cache-type", "observe", "--cache-mb", "1"]) == 1
    with closing(sqlite3.connect(dest / "harvest.db")) as db:
        assert db.execute("select decoder,state,reason from work order by decoder").fetchall() == [
            ("listen-datv-dvbs-125", "error", "ReaderError"),
            ("observe", "done", None),
        ]
        assert db.execute("select hz,visits from harvest").fetchall() == [(hz + 2_000_000, 1)]
        (cut,) = db.execute("select cut from intervals").fetchone()
        assert json.loads(cut)["sigmf"]
    assert cli.main([*base, "--from-cache", "--channel", f"{hz + 2_000_000}:15000:pocsag"]) == 0
    with closing(sqlite3.connect(dest / "harvest.db")) as db:
        assert db.execute("select decoder,hz from replays").fetchall() == [
            ("pocsag", hz + 2_000_000)
        ]


def test_failed_middle_reader_preserves_neighbours_on_retry(tmp_path, monkeypatch):
    hz = 437_000_000
    iq = mix([], hz, 1_000_000, 0.2, np.random.default_rng(18))
    meta = write_scene(tmp_path, "middle", iq, hz, 1_000_000)
    monkeypatch.setenv("PATH", str(tmp_path))
    requests = parse(
        [
            f"{hz - 200000}:200000:observe",
            f"{hz}:200000:listen-datv-dvbs-125:detector",
            f"{hz + 200000}:15000:observe",
        ]
    )
    work = decode.Work(
        tmp_path / "middle.sigmf-meta",
        meta,
        requests,
        0,
        False,
        tmp_path,
        True,
        raise_scan_errors=True,
    )
    expected = decode.scan(work, None)
    rows, errors, seconds, digest = expected
    assert errors == {requests[1]: "ReaderError"}
    assert set(rows) == {(requests[0], 0), (requests[2], 0)} and seconds == 0.2 and digest
    monkeypatch.setattr(stream, "PASS_RATE", 500000)
    work = replace(work, checkpoint=True)
    assert decode.scan(work, None) == expected
    # A worker retry must still report the failed request after restoring pass one.
    assert decode.scan(work, None) == expected


def test_missing_program_before_first_window_is_request_scoped(tmp_path, monkeypatch):
    from airsweeper.detectors.paging import Pocsag

    iq = mix([], CENTRE, 192000, 0.2, np.random.default_rng(19))
    meta = write_scene(tmp_path, "tools", iq, CENTRE, 192000)
    monkeypatch.setattr(Pocsag, "needs", ("synthetic-missing-reader",))
    monkeypatch.setenv("PATH", str(tmp_path))
    requests = parse([f"{CENTRE}:40000:pocsag", f"{CENTRE + 30000}:15000:observe"])
    work = decode.Work(
        tmp_path / "tools.sigmf-meta",
        meta,
        requests,
        0,
        False,
        tmp_path,
        True,
        raise_scan_errors=True,
    )
    expected = decode.scan(work, None)
    assert expected[1] == {requests[0]: "MissingTool"} and expected[3]
    monkeypatch.setattr(stream, "PASS_RATE", 100000)
    assert decode.scan(work, None) == expected


@pytest.mark.parametrize("failure", ["read", "identity", "digest"])
def test_recording_failure_aborts_remaining_passes(tmp_path, monkeypatch, failure):
    iq = mix([], CENTRE, 192000, 0.2, np.random.default_rng(20))
    meta = write_scene(tmp_path, "broken", iq, CENTRE, 192000)
    requests = parse([f"{CENTRE + i}:40000:observe" for i in (0, 10000, 20000)])
    path = tmp_path / "broken.sigmf-meta"
    work = decode.Work(path, meta, requests, 0, False, tmp_path, True, checkpoint=True)
    read = stream.sequential_blocks
    started = 0

    def interrupt(*args, **kwargs):
        nonlocal started
        started += 1
        if started == 2:
            if failure == "read":
                raise OSError("synthetic input failed")
            if failure == "digest":
                # Same file stamp, different bytes delivered to the second pass.
                other = tmp_path / "other"
                other.mkdir()
                write_scene(other, "broken", -iq, CENTRE, 192000)
                args = (other, *args[1:])
            else:
                stamp = path.stat().st_mtime_ns + 1_000_000_000
                os.utime(path, ns=(stamp, stamp))
        yield from read(*args, **kwargs)

    monkeypatch.setattr(stream, "PASS_RATE", 100000)
    monkeypatch.setattr(stream, "sequential_blocks", interrupt)
    if failure == "read":
        assert decode.scan(work, None) == ({}, dict.fromkeys(requests, "OSError"), 0, None)
    else:
        with pytest.raises(RecordingError, match="recording changed"):
            decode.scan(work, None)
        if failure == "identity":
            with pytest.raises(ValueError, match="changed since interruption"):
                decode.scan(work, None)
    assert started == 2


def test_busy_recording_completes(tmp_path, capsys):
    # 33 different tunings at 2 MS/s each, just over the old 64 MS/s ceiling.
    iq = mix([], CENTRE, 2_000_000, 0.4, np.random.default_rng(4))
    write_scene(tmp_path, "busy", iq, CENTRE, 2_000_000)
    centres = [CENTRE + i * 10000 for i in range(-16, 17)]
    channels = [arg for hz in centres for arg in ("--channel", f"{hz}:1010000:observe")]
    code = cli.main(["cluster-plan", str(tmp_path), "--reader", "observe", *channels])
    preview = capsys.readouterr()
    assert code == 0, preview.err
    entry = json.loads(preview.out)
    assert entry["passes"] == 5
    assert entry["cost"] > 33 * entry["seconds"]
    result = tmp_path / "result"
    args = ["harvest", "--data", str(result), "--retain", entry["metadata"], *channels]
    # Give the CLI its own process so the worker peak excludes earlier tests.
    measure = """
import resource
import sys
import time
from airsweeper import cli

start = time.monotonic()
code = cli.main(sys.argv[1:])
rss = resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss
print(time.monotonic() - start, rss / (2**20 if sys.platform == 'darwin' else 1024))
sys.exit(code)
"""
    run = subprocess.run(
        [sys.executable, "-c", measure, *args],
        check=True,
        capture_output=True,
        text=True,
        timeout=120,
    )
    seconds, peak = map(float, run.stdout.splitlines()[-1].split())
    budget = entry["memory_mib"]
    print(f"66 MS/s in 5 passes: {seconds:.2f} s, peak {peak:.1f} MiB of {budget} MiB")
    assert 0 < peak <= budget < 700
    with closing(sqlite3.connect(result / "harvest.db")) as db:
        assert db.execute("select hz,visits from harvest order by hz").fetchall() == [
            (hz, 1) for hz in centres
        ]
