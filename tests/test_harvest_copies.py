"""Calls that were read at several tunings. Every call here is made up."""

import hashlib
import json
import wave
from datetime import datetime, timedelta

import numpy as np
import pytest

from airsweeper import listen, listen_search
from airsweeper.harvest import calls as assembly
from airsweeper.harvest import copies, decode, leases, mark_copies, parse, replica, store
from airsweeper.synth.scene import write_scene

pytest_plugins = ["tests.test_listen_search"]
HZ = 200_000_000
RATE = 48_000


def call(offset=0, start=1.0, seconds=4.0, *, flag=None, slot=1, parties=("11", "22"), **more):
    source, destination = parties
    return {
        "offset": offset,
        "start": start,
        "seconds": seconds,
        "encrypted": flag,
        "slot": slot,
        "source": source,
        "destination": destination,
        "time_basis": "onset",
        **more,
    }


def harvest(folder, monkeypatch, calls, length=8, minute=0):
    """Run the real harvest over silence. The calls stand in for what the DMR reader finds."""
    write_scene(
        folder,
        folder.name,
        np.zeros(length * RATE, "complex64"),
        HZ,
        RATE,
        start=f"2026-01-01T00:{minute:02}:00Z",
    )

    def reader(cut, hz, iq, mode, *, work, codec):
        found = []
        for n, item in enumerate(calls):
            made = dict(item)
            start, seconds = made.pop("start"), made.pop("seconds")
            first = max(cut.first, round(start * RATE))
            stop = min(cut.stop, round((start + seconds) * RATE))
            if hz != HZ + made.pop("offset") or first >= stop:
                continue
            late, basis = made.pop("flag_from", None), made.pop("flag_basis", "onset")
            if late is not None and cut.stop > late * RATE:
                made |= {"encrypted": True, "time_basis": basis}
            name = "" if made["encrypted"] else f"{n}.wav"
            if name:
                with wave.open(str(work / name), "wb") as out:
                    out.setparams((1, 2, 8000, 0, "NONE", ""))
                    out.writeframes(bytes(round((stop - first) / RATE * 8000) * 2))
            when = cut.start + timedelta(seconds=(first - cut.first) / RATE)
            found.append(
                {
                    **made,
                    "utc": when.isoformat(),
                    "onset_utc": when.isoformat(),
                    "sample_offset": first,
                    "frequency_hz": hz,
                    "mode": "dmr",
                    "status": "encrypted-skip" if made["encrypted"] else "audio",
                    "seconds": (stop - first) / RATE,
                    "file": name,
                }
            )
        return listen.Batch(calls=found)

    monkeypatch.setattr(listen, "decode_channel", reader)
    monkeypatch.setattr(listen, "_encode", lambda folder, call, *_: call.wav.name)
    plan = parse([f"{HZ + n}:12500:listen-dmr" for n in sorted({c["offset"] for c in calls})])
    out = folder / "result"
    with store.connect(out, {}) as (db, ident):
        meta = folder / f"{folder.name}.sigmf-meta"
        job = store.claim(db, meta, plan, 0, False, False, out, True, False)
        assert job
        result = decode.scan(job, None)
        assert not result[1]
        store.finish(db, ident, job, *result)
        rows = db.execute(
            """SELECT frequency_hz,coalesce(slot,0),source,encrypted,status,mp3,fields,event_key
            FROM calls ORDER BY utc,frequency_hz,slot,source"""
        ).fetchall()
    assert len(list((out / "audio").glob("*.mp3"))) == sum(row[5] is not None for row in rows)
    for row in rows:
        assert (row[5] is None) == bool(row[3]) == (row[4] == "encrypted-skip")
    return rows


def loose(basis, start, seconds, **more):
    """An indication that the reader could not tie to a call: a burst, or a whole transmission."""
    return call(400, start, seconds, flag=True, time_basis=basis, event_index=start, **more)


def decoded(basis, **more):
    """A call with speech. The reader timed it in one of three ways, then found it encrypted."""
    return call(flag=True, time_basis=basis, headers=2, **more)


OTHER = ("11", "33")
CASES = {
    # One call at tunings up to 800 Hz apart, with the flag in one reading only.
    "copies": ([call(-800), call(-400, flag=True), call(0), call(400, flag=False)], [1, 1, 1, 1]),
    "late flag": ([call(start=50, seconds=11.5, flag_from=61)], [1, 1]),
    "late flag, link": ([call(start=50, seconds=11.5, flag_from=61, flag_basis="link")], [1, 1]),
    "late flag, elapsed": (
        [call(start=50, seconds=11.5, flag_from=61, flag_basis="elapsed")],
        [1, 1],
    ),
    # The first part ends after 66 seconds, the second one where the flag is found.
    "late flag, long call": (
        [call(start=50, seconds=80, time_basis="elapsed", flag_from=125, flag_basis="elapsed")],
        [1, 1, 1],
    ),
    # The clear reading begins long after the start of the encrypted one.
    **{
        f"later in a call, {basis}": (
            [decoded(basis), call(400, start=3.5, seconds=1.4)],
            [1, 1],
        )
        for basis in ("onset", "elapsed", "link")
    },
    "link call and the next": (
        [decoded("link"), call(400), call(start=5.05, seconds=2)],
        [1, 1, 0],
    ),
    "piece of a link call": (
        [decoded("link", start=3, seconds=0.02), call(400), call(start=5.05, seconds=2)],
        [1, 1, 0],
    ),
    "link call, no header count": (
        [call(flag=True, time_basis="link"), call(400, start=3.5, seconds=1.4)],
        [1, 1],
    ),
    "by steps": ([call(-2500, flag=True), call(0), call(2500)], [1, 1, 1]),
    "slot not read": ([call(flag=True), call(400, slot=None)], [1, 1]),
    "part of it": ([call(flag=True), call(400, start=3.5, seconds=1.4)], [1, 1]),
    "other slot": ([call(flag=True), call(slot=2), call(400, slot=2)], [1, 0, 0]),
    "neighbour": ([call(flag=True), call(6250)], [1, 0]),
    "half a channel": ([call(flag=True), call(3125)], [1, 0]),
    "other parties": ([call(flag=True), call(400, parties=OTHER)], [1, 0]),
    "no parties": ([call(flag=True, parties=("0", "0")), call(400, parties=("0", "0"))], [1, 0]),
    "one party": ([call(flag=True, parties=("11", "0")), call(400, parties=("11", "0"))], [1, 0]),
    "only unknown": ([call(-400), call(0), call(400)], [0, 0, 0]),
    "clear and unknown": ([call(flag=False), call(400)], [0, 0]),
    # The next call of the same radio. Estimated times can run a little into each other.
    "next call": ([call(flag=True), call(400, start=4.6, seconds=3)], [1, 0]),
    # An indication that is not tied to a call marks the only call that it can be about.
    "window of one": ([loose("range", 1, 5), call(start=1.5)], [1, 1]),
    "window of two": (
        [loose("range", 1, 5), call(seconds=2.4), call(start=3.5, seconds=2.4)],
        [0, 1, 0],
    ),
    "burst in one": ([loose("link", 2, 0.0275), call()], [1, 1]),
    "burst between": ([loose("link", 3.05, 0.0275), call(seconds=2), call(start=3.12)], [0, 1, 0]),
    "run of headers": (
        [
            *(
                loose("link", 1 + n * 0.06, 0.0275, _link_run=(0, RATE, 3, 0.1475))
                for n in range(3)
            ),
            call(),
        ],
        [1, 1],
    ),
    "at once after": ([call(flag=True, start=1, seconds=3.1), call(start=4.1, seconds=3)], [1, 0]),
    "at once after, elapsed, at a cut": (
        [decoded("elapsed", seconds=3), call(start=4, seconds=3, time_basis="elapsed")],
        [1, 0],
    ),
    "at once after, elapsed": (
        [decoded("elapsed", seconds=3.1), call(start=4.1, seconds=3, time_basis="elapsed")],
        [1, 0],
    ),
}


def run(folder, monkeypatch, name, minute=0):
    calls, _ = CASES[name]
    monkeypatch.setattr(assembly, "MAX_SAMPLES", 66 * assembly.RATE)
    length = round(max(c["start"] + c["seconds"] for c in calls)) + 2
    return harvest(folder, monkeypatch, calls, length, minute)


@pytest.mark.parametrize("name", CASES)
def test_whole_call_decides(tmp_path, monkeypatch, name):
    rows = run(tmp_path, monkeypatch, name)
    assert [row[3] for row in rows] == CASES[name][1]


def test_loaded_results_get_the_same_answer(postgres, tmp_path, monkeypatch):
    """Results from before the rule, one recording for each case, and then the correction."""
    pg, _ = postgres
    pg.execute(leases.SCHEMA, prepare=False)
    replica.initialise(pg)
    keys = {}
    with monkeypatch.context() as before:
        before.setattr(copies, "twins", lambda readings: set())
        for n, name in enumerate(CASES):
            folder = tmp_path / f"case{n}"
            folder.mkdir()
            keys[name] = [row[7] for row in run(folder, before, name, n)]
            digest = hashlib.sha256(name.encode()).hexdigest()
            path = folder / "result" / "harvest.db"
            listen_search.sync(pg, path, owner=digest, part="events", digest=digest)
    mark_copies.correct(pg, apply=True)
    now = dict(
        pg.execute("SELECT event_key,encrypted FROM radio.event WHERE kind='call'").fetchall()
    )
    found = {name: [int(now[key]) for key in keys[name]] for name in CASES}
    assert found == {name: expected for name, (_, expected) in CASES.items()}


def test_marked_copy_keeps_its_data_and_key(tmp_path, monkeypatch):
    for name in ("clear", "marked"):
        (tmp_path / name).mkdir()
    before = harvest(tmp_path / "clear", monkeypatch, [call(0), call(400, colour="3")])
    after = harvest(tmp_path / "marked", monkeypatch, [call(0, flag=True), call(400, colour="3")])
    (old,), (new,) = ([row for row in rows if row[0] == HZ + 400] for rows in (before, after))
    assert old[7] == new[7]
    fields = json.loads(new[6])
    assert (fields["destination"], fields["colour"], fields["seconds"]) == ("22", "3", 4)
    assert datetime.fromisoformat(fields["utc"])
