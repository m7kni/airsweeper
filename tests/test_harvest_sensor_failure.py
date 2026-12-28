"""A failed external reader leaves other windows and readers intact."""

import json
import subprocess
from dataclasses import replace
from types import SimpleNamespace

import numpy as np
import pytest

from airsweeper import listen_sensors
from airsweeper.harvest import decode, parse, store
from airsweeper.listen_readers import ReaderError
from airsweeper.synth import scene


@pytest.mark.parametrize("prior", [False, True])
def test_crashed_middle_window(tmp_path, monkeypatch, prior):
    centre, rate = 200_000_000, 160_000
    iq = scene.mix([], centre, rate, 10, np.random.default_rng(13))
    scene.write_scene(tmp_path, "noise", iq, centre, rate)
    path = tmp_path / "noise.sigmf-meta"
    requests = parse([f"{centre}:60000:packet-sensor-rtl433", f"{centre}:60000:observe"])
    calls = -3 if prior else 0

    def external(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise subprocess.CalledProcessError(-11, "rtl_433")
        reading = {"model": "Toyota", "mic": "CRC", "time": 1.6, "value": calls}
        return SimpleNamespace(stdout=json.dumps(reading).encode())

    monkeypatch.setattr(listen_sensors, "run_program", external)
    with store.connect(tmp_path, {}) as (db, run):
        if prior:
            original = store.claim(db, path, requests[:1], 0, False, False, tmp_path, True, False)
            assert original is not None
            store.finish(db, run, original, *decode.scan(original, None))
        work = store.claim(db, path, requests, 0, False, prior, tmp_path, True, False)
        assert work is not None
        work = replace(work, checkpoint=True)
        result = decode.scan(work, None)
        rows, errors, *_ = result
        assert errors == {requests[0]: "ReaderError"}
        assert calls == 3
        assert [a[-1] for a in rows[requests[0], 0].attempts] == ["found", "error", "found"]
        assert rows[requests[1], 0].visits == 3
        store.finish(db, run, work, *result)
        factory = db.row_factory
        db.row_factory = None
        expected = [(1,), (-1,), (3,)] if prior else [(1,), (3,)]
        assert (
            db.execute(
                "select json_extract(fields,'$.decoded.value') from messages order by sample_offset"
            ).fetchall()
            == expected
        )
        assert db.execute(
            "select state, reason from work where decoder='packet-sensor-rtl433'"
        ).fetchone() == ("error", "ReaderError")
        assert db.execute(
            "select state from interval_work where decoder='packet-sensor-rtl433' order by first"
        ).fetchall() == [("found",), ("error",), ("found",)]

        db.row_factory = factory
        retry = store.claim(db, path, requests, 0, False, False, tmp_path, True, False)
        assert retry is not None and retry.requests == requests[:1]
        retry = replace(retry, checkpoint=True)
        rerun = decode.scan(retry, None)
        assert not rerun[1] and calls == 6
        store.finish(db, run, retry, *rerun)
        assert [
            row[0]
            for row in db.execute(
                "select json_extract(fields,'$.decoded.value') from messages order by sample_offset"
            )
        ] == [4, 5, 6]
        assert store.claim(db, path, requests, 0, False, False, tmp_path, True, False) is None


def test_crash_at_sensor_boundary(tmp_path, monkeypatch):
    centre, rate = 200_000_000, 160_000
    iq = scene.mix([], centre, rate, 10, np.random.default_rng(19))
    scene.write_scene(tmp_path, "boundary", iq, centre, rate)
    path = tmp_path / "boundary.sigmf-meta"
    requests = parse([f"{centre}:60000:packet-sensor-rtl433"])
    # Windows span [0, 4), [3.5, 8) and [7.5, 10). The first report on
    # retry shares its timestamp with a different report in the failed cut.
    reports = iter([[(1, 1)], [(0.5, 2), (1.5, 3)], [(1, 4)], [(4, 5)], None, [(2.5, 6)]])

    def external(*args, **kwargs):
        readings = next(reports)
        if readings is None:
            raise ReaderError("synthetic process failure")
        for delay, value in readings:
            yield delay, "CRC", {"model": "Synthetic", "value": value}

    monkeypatch.setattr(listen_sensors, "external", external)
    with store.connect(tmp_path, {}) as (db, run):
        for repeat in (False, True):
            work = store.claim(db, path, requests, 0, False, repeat, tmp_path, True, False)
            assert work is not None
            result = decode.scan(work, None)
            assert result[1] == ({requests[0]: "ReaderError"} if repeat else {})
            if repeat:
                assert [
                    (item["sample_offset"], item["window_first"] + item["window_samples"])
                    for kind, item in result[0][requests[0], 0].output
                    if kind == "messages"
                ] == [(4 * rate, 4 * rate), (10 * rate, 10 * rate)]
            store.finish(db, run, work, *result)
        assert [
            tuple(row)
            for row in db.execute(
                "select sample_offset, json_extract(fields,'$.decoded.value') from messages order by 1,2"
            )
        ] == [(4 * rate, 2), (4 * rate, 5), (5 * rate, 3), (10 * rate, 6)]
        assert store.claim(db, path, requests, 0, False, False, tmp_path, True, False) is not None


def test_missing_program_stops_reader(tmp_path, monkeypatch):
    centre, rate = 200_000_000, 160_000
    iq = scene.mix([], centre, rate, 5, np.random.default_rng(2))
    meta = scene.write_scene(tmp_path, "missing", iq, centre, rate)
    requests = parse([f"{centre}:60000:packet-sensor-rtl433"])
    calls = 0

    def missing(*args, **kwargs):
        nonlocal calls
        calls += 1
        raise FileNotFoundError

    monkeypatch.setattr(listen_sensors, "run_program", missing)
    work = decode.Work(tmp_path / "missing.sigmf-meta", meta, requests, 0, False, tmp_path, True)
    rows, errors, *_ = decode.scan(work, None)
    assert not rows and errors == {requests[0]: "ReaderError"}
    assert calls == 1
