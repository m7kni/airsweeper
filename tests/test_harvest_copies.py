"""Calls that were read at several tunings. Every call here is made up."""

import hashlib
import json
import random
import sqlite3
import wave
from contextlib import closing
from datetime import datetime, timedelta

import numpy as np
import pytest

from airsweeper import listen, listen_search, listen_store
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
            if made["encrypted"]:
                made["event_index"] = listen_store.call_index(made["source"], made["destination"])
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
    plan = parse([f"{HZ + n}:12500:listen-dmr" for n in sorted({c["offset"] for c in calls})])
    out = folder / "result"
    with store.connect(out, {}) as (db, ident):
        meta = folder / f"{folder.name}.sigmf-meta"
        job = store.claim(db, meta, plan, 0, False, False, out, True, False)
        assert job
        result = decode.scan(job, None)
        assert not result[1]
        store.finish(db, ident, job, *result)
    # Read the committed result after the writer's normal conversation rebuild.
    with closing(sqlite3.connect(out / "harvest.db")) as db:
        rows = db.execute(
            """SELECT frequency_hz,coalesce(slot,0),source,encrypted,status,mp3,fields,event_key
            FROM calls ORDER BY utc,frequency_hz,slot,source"""
        ).fetchall()
    assert len(list((out / "audio").glob("*.mp3"))) == sum(row[5] is not None for row in rows)
    for row in rows:
        assert (row[4] == "encrypted-skip") == bool(row[3])
        assert row[5] is not None or row[3]
    return rows


def loose(basis, start, seconds, **more):
    """An indication that the reader could not tie to a call: a burst, or a whole transmission."""
    return call(400, start, seconds, flag=True, time_basis=basis, **more)


def decoded(basis, **more):
    """A call with speech. The reader timed it in one of three ways, then found it encrypted."""
    return call(flag=True, time_basis=basis, headers=2, **more)


def headers(offset, start, count=3, gap=0.06, **more):
    """Repeated encrypted headers without a call. The store makes one row of them."""
    run = (0, round(start * RATE), count, (count - 1) * gap + 0.0275)
    return [
        {**loose("link", start + n * gap, 0.0275, _link_run=run, **more), "offset": offset}
        for n in range(count)
    ]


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
    "run of headers": ([*headers(400, 1), call()], [1, 1]),
    "run before the call": ([*headers(400, 1), call(start=1.2)], [1, 1]),
    "run after the call": ([call(seconds=2), *headers(400, 3.1)], [1, 1]),
    "run long before the call": ([*headers(400, 1), call(start=1.3)], [1, 0]),
    "run between": ([call(seconds=2), *headers(400, 3.05), call(start=3.25)], [0, 1, 0]),
    "run in a pause": ([*headers(400, 1, 2, 0.9), call(start=1.3, seconds=0.3)], [1, 1]),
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


def run(folder, monkeypatch, calls, minute=0, split=66):
    """A call longer than "split" seconds becomes several parts, as after 30 minutes in fact."""
    monkeypatch.setattr(assembly, "MAX_SAMPLES", round(split * assembly.RATE))
    length = round(max(c["start"] + c["seconds"] for c in calls)) + 2
    return harvest(folder, monkeypatch, calls, length, minute)


@pytest.mark.parametrize("name", CASES)
def test_whole_call_decides(tmp_path, monkeypatch, name):
    rows = run(tmp_path, monkeypatch, CASES[name][0])
    assert [row[3] for row in rows] == CASES[name][1]


@pytest.mark.parametrize(
    "seconds,start,expected", [(None, 2, True), (0.4, 2, True), (None, 3, False), (0.4, 3, False)]
)
def test_copy_order_before_store(seconds, start, expected):
    def reading(at, duration, flag, offset=0):
        row = call(flag=flag, colour=3, group=True)
        row.update(mode="dmr", frequency_hz=HZ + offset, sample_offset=at * RATE, seconds=duration)
        return copies.reading(row, RATE)

    first, second = reading(2, seconds, True), reading(start, 1, None)
    for pair in ((first, second), (second, first)):
        assert copies.twins(pair) == ({pair.index(second)} if expected else set())
    donor = reading(2, seconds, False, 400)
    for pair in ((donor, second), (second, donor)):
        assert copies.clear_copies(pair, set()) == (
            {pair.index(second)} if expected and seconds else set()
        )


def test_copy_order_after_store(postgres, tmp_path):
    from tests.reader_results import Reading, publisher

    pg, _ = postgres
    pg.execute(leases.SCHEMA, prepare=False)
    replica.initialise(pg)
    publish = publisher(pg, tmp_path)
    recording = {
        "path": "example",
        "uid": listen_store._key("recording", "example"),
        "start": "2026-01-01T00:00:00Z",
        "fs": 48000,
    }

    def event(at, duration, flag):
        return Reading(
            listen_store._key("example", int(flag)),
            "dmr",
            "call",
            f"2026-01-01T00:00:0{at}Z",
            HZ,
            {
                "encrypted": int(flag),
                "seconds": duration,
                "slot": 1,
                "status": "encrypted-skip" if flag else "unknown",
            },
            {"source": "11", "destination": "22", "time_basis": "onset"},
        )

    for duration in (None, 0.4):
        for start in (2, 3):
            first, second = event(2, duration, True), event(start, 1, False)
            outcomes = []
            for pair in ((first, second), (second, first)):
                publish("example", "calls", pair, recording=recording)
                (uid,) = pg.execute("SELECT uid FROM recording").fetchone()
                rows = mark_copies.correct(pg).get(uid, [])
                outcomes.append([key for _, key, _, _ in rows])
            assert outcomes == ([[second.event_key]] * 2 if start == 2 else [[], []])


@pytest.mark.parametrize(
    "layout", ["guard", "overlap", "pause", "later", "left", "split", "withheld", "short"]
)
def test_pcm_run_ownership(tmp_path, monkeypatch, layout):
    from airsweeper.sigmf import Meta

    meta = Meta("demo", "cf32_le", RATE, HZ, 66 * RATE, "2026-01-01T00:00:00Z", "demo")
    calls = assembly.Calls(meta, tmp_path)
    calls.root.mkdir()
    pcm = np.arange(4 * 8000, dtype="<i2")
    captured = []

    def encode(command, folder, seconds):
        with wave.open(command[command.index("-i") + 1], "rb") as wav:
            captured.append(wav.readframes(wav.getnframes()))
        (folder / command[-1]).write_bytes(b"marker")

    monkeypatch.setattr(listen, "run", encode)

    def batch(name, spans, samples):
        with wave.open(str(calls.root / name), "wb") as wav:
            wav.setparams((1, 2, 8000, 0, "NONE", ""))
            wav.writeframes(samples.tobytes())
        row = {
            "sample_offset": spans[0][0] * RATE,
            "seconds": len(samples) / 8000,
            "frequency_hz": HZ,
            "mode": "dmr",
            "slot": 1,
            "file": name,
            "voice_runs": spans,
            "encrypted": layout == "withheld",
        }
        return [("calls", row)]

    continuous = layout in ("guard", "overlap")
    runs = [[58, 62]] if continuous else [[58, 59], [61, 64]]
    if layout == "short":
        # The total audio is known but either run could have ended early.
        # Keep both upper bounds, and send each PCM sample once.
        runs = [[58, 59], [59.5, 60.66]]
        pcm = pcm[:14880]
    original = batch("one.wav", runs, pcm)
    if layout == "split":
        monkeypatch.setattr(assembly, "MAX_SAMPLES", 2 * 8000)
    rows = [] if layout == "left" else calls.feed(original, 56 * RATE, 60 * RATE)
    if layout != "guard":
        next_batch = original
        if layout == "overlap":
            next_batch = batch("two.wav", [[59, 62]], pcm[8000:])
        if layout == "later":
            next_batch = batch("two.wav", [[61, 64]], pcm[8000:])
        rows += calls.feed(next_batch, 60 * RATE, 66 * RATE)
    calls.finish()
    expected = {
        "guard": ([[[58, 60]]], [pcm[:16000]]),
        "left": ([[[61, 64]]], [pcm[8000:]]),
        "split": ([[[58, 59], [61, 62]], [[62, 64]]], [pcm[:16000], pcm[16000:]]),
    }
    spans, chunks = expected.get(layout, ([runs], [pcm]))
    assert [row["voice_runs"] for _, row in rows] == spans
    assert [row["sample_offset"] for _, row in rows] == [part[0][0] * RATE for part in spans]
    assert [row["seconds"] for _, row in rows] == [len(chunk) / 8000 for chunk in chunks]
    if layout == "withheld":
        assert not captured and all(row["encrypted"] and not row["file"] for _, row in rows)
    else:
        assert captured == [chunk.tobytes() for chunk in chunks]


def test_voice_runs_cross_window_once(tmp_path, monkeypatch):
    # The decoder delivers the two halves of one call across the 60 s window.
    # The following call has the same parties and slot, but a different start.
    rows = run(
        tmp_path,
        monkeypatch,
        [
            call(start=56, seconds=4, voice_runs=[[56, 60]]),
            call(start=60, seconds=2, voice_runs=[[60, 61], [63, 64]]),
            call(start=66, seconds=1, voice_runs=[[66, 67]]),
        ],
    )
    joined, following = [json.loads(row[6]) for row in rows]
    assert joined["seconds"] == 6 and joined["sample_offset"] == 56 * RATE
    assert joined["voice_runs"] == [[56, 60], [60, 61], [63, 64]]
    assert following["voice_runs"] == [[66, 67]]


def test_voice_runs_belong_to_one_output_part(tmp_path, monkeypatch):
    rows = run(
        tmp_path,
        monkeypatch,
        [call(start=1, seconds=4, voice_runs=[[1, 3], [5, 7]])],
        split=2,
    )
    parts = [json.loads(row[6]) for row in rows]
    assert [part["voice_runs"] for part in parts] == [[[1, 3]], [[5, 7]]]
    assert [part["seconds"] for part in parts] == [2, 2]


@pytest.mark.parametrize("kind", ["burst", "call", "clear"])
def test_voice_runs_after_load(postgres, tmp_path, monkeypatch, kind):
    pg, _ = postgres
    pg.execute(leases.SCHEMA, prepare=False)
    replica.initialise(pg)
    spans = [[1, 2.8], [20, 21.8]]
    calls = []
    # Each pair is independent. Old rows alone use the continuous interval,
    # whereas a new reading and an old copy must share actual time on air.
    for source, at, timed in [
        (11, 20.5, True),
        (12, 3.5, True),
        (13, 20.5, False),
        (14, 3.5, False),
    ]:
        pair = (str(source), "22")
        offset = (source - 11) * 800
        first = call(offset, seconds=3.6, parties=pair, colour=5)
        if timed:
            first.update(voice_runs=spans, time_basis="frame")
        calls.append(first)
        if kind == "burst":
            calls.append(
                loose("link", at, 0.0275, parties=pair, burst=True, colour=5)
                | {"offset": offset + 400}
            )
        else:
            calls.append(call(offset + 400, at, 0.4, parties=pair, flag=kind != "clear", colour=5))
    # Load the reader's observations before the two correction passes.
    with monkeypatch.context() as before:
        before.setattr(copies, "twins", lambda readings: set())
        before.setattr(copies, "clear_copies", lambda readings, blocked: set())
        harvest(tmp_path, before, calls, length=24)
    digest = hashlib.sha256(kind.encode()).hexdigest()
    listen_search.sync(
        pg, tmp_path / "result" / "harvest.db", owner=digest, part="events", digest=digest
    )
    loaded = pg.execute(
        """SELECT event_key, fields->>'source', fields->'voice_runs' FROM radio.event
        WHERE kind='call' AND sample_start=%s ORDER BY fields->>'source'""",
        (RATE,),
    ).fetchall()
    assert [row[2] for row in loaded] == [spans, spans, None, None]
    changed = mark_copies.correct(pg, apply=True, clear=kind == "clear")
    keys = {key for rows in changed.values() for _, key, _, _ in rows}
    assert [source for key, source, _ in loaded if key in keys] == ["11", "14"]
    assert not mark_copies.correct(pg, clear=kind == "clear")


def test_only_an_identified_direct_copy_can_confirm_clear(tmp_path, monkeypatch):
    rows = run(
        tmp_path,
        monkeypatch,
        [
            call(flag=False, colour=5, group=True, privacy_evidence="embedded LC"),
            call(400, colour=5),
            call(800, colour=6),
            call(1200, colour=5, slot=None),
            call(1600, colour=5, parties=OTHER),
            call(2000, colour=5, group=False),
            call(2400),
            call(3200, colour=5),  # through another copy only
            call(400, start=5.1, seconds=1, colour=5),  # next transmission
        ],
    )
    fields = [json.loads(row[6]) for row in rows]
    assert [f["encrypted"] for f in fields] == [False, False] + [None] * 7
    assert [f.get("privacy_evidence") for f in fields] == ["embedded LC", "clear copy"] + [None] * 7
    assert all(row[5] for row in rows)


def test_encrypted_copy_overrules_clear_evidence(tmp_path, monkeypatch):
    rows = run(
        tmp_path,
        monkeypatch,
        [
            call(flag=False, colour=5, privacy_evidence="embedded LC"),
            call(400, colour=5),
            call(800, colour=5, flag=True, privacy_evidence="PI header"),
        ],
    )
    assert [row[3] for row in rows] == [1, 1, 1]
    assert [json.loads(row[6])["privacy_evidence"] for row in rows] == [
        "encrypted copy",
        "encrypted copy",
        "PI header",
    ]


def test_derived_copy_restriction_matches_second_receiver(tmp_path):
    start = "2026-01-01T00:00:00Z"

    def recording(name):
        return {
            "path": str(tmp_path / f"{name}.sigmf-data"),
            "radio": name,
            "start": start,
            "hz": HZ,
            "fs": RATE,
            "samples": 2 * RATE,
        }

    def call_row(hz, offset, utc, *, encrypted, file, **more):
        return {
            "mode": "dmr",
            "frequency_hz": hz,
            "sample_offset": offset,
            "utc": utc,
            "seconds": 2,
            "slot": 1,
            "source": "11",
            "destination": "22",
            "event_index": 0,
            "encrypted": encrypted,
            "status": "encrypted-skip" if encrypted else "audio",
            "file": file,
            **more,
        }

    secret = call_row(HZ, 0, start, encrypted=True, file="")
    tagged = call_row(
        HZ + 400,
        480,
        "2026-01-01T00:00:00.010000Z",
        encrypted=False,
        file="a.mp3",
    )
    readings = [copies.reading(secret, RATE), copies.reading(tagged, RATE)]
    assert copies.twins(readings) == {1}
    tagged["privacy_evidence"] = "encrypted copy"
    other = call_row(
        HZ + 400,
        480,
        "2026-01-01T00:00:00.010000Z",
        encrypted=False,
        file="b.mp3",
    )
    path = tmp_path / "listen.db"
    with listen_store.run(path, {}) as (db, run):
        listen_store.replace(
            db,
            run,
            tmp_path,
            [("calls", secret)],
            recording("A"),
            frequency_hz=HZ,
            decoder="listen-dmr",
            generation=1,
        )
        listen_store.replace(
            db,
            run,
            tmp_path,
            [("calls", tagged)],
            recording("A"),
            frequency_hz=HZ + 400,
            decoder="listen-dmr",
            generation=1,
        )
        listen_store.replace(
            db,
            run,
            tmp_path,
            [("calls", other)],
            recording("B"),
            frequency_hz=HZ + 400,
            decoder="listen-dmr",
            generation=1,
        )
    with closing(sqlite3.connect(path)) as db:
        rows = {
            (radio, hz): (encrypted, status, mp3, json.loads(fields))
            for radio, hz, encrypted, status, mp3, fields in db.execute(
                """SELECT r.radio,c.frequency_hz,c.encrypted,c.status,c.mp3,c.fields
                FROM calls c JOIN recordings r ON r.id=c.recording"""
            )
        }
        observations = {
            (radio, hz, encrypted, available, restricted)
            for radio, hz, encrypted, available, restricted in db.execute(
                """SELECT r.radio,c.frequency_hz,o.encrypted,o.available,o.restricted
                FROM call_observations o JOIN calls c ON c.id=o.call
                JOIN recordings r ON r.id=c.recording"""
            )
        }
    assert rows[("A", HZ)][:3] == (1, "encrypted-skip", None)
    assert rows[("A", HZ + 400)][:3] == (1, "encrypted-skip", str(tmp_path / "a.mp3"))
    assert rows[("B", HZ + 400)][:3] == (1, "encrypted-skip", str(tmp_path / "b.mp3"))
    for key, name in (("A", "a.mp3"), ("B", "b.mp3")):
        stored = rows[(key, HZ + 400)][3]
        assert stored["file"] == name
        assert stored["encrypted"] is False
        assert stored["status"] == "audio"
    assert observations == {
        ("A", HZ, 1, 0, 1),
        ("A", HZ + 400, 0, 1, 1),
        ("B", HZ + 400, 0, 1, 1),
    }


def corrected(pg, tmp_path, monkeypatch, recordings, split=66):
    """The answer for results from before the rule, after store, load and correction.

    By recording, and then by call key in the order of the stored rows.
    """
    pg.execute(leases.SCHEMA, prepare=False)
    replica.initialise(pg)
    keys = {}
    with monkeypatch.context() as before:
        before.setattr(copies, "twins", lambda readings: set())
        for n, (name, calls) in enumerate(recordings.items()):
            folder = tmp_path / f"old{n}"
            folder.mkdir()
            keys[name] = [row[7] for row in run(folder, before, calls, n, split)]
            digest = hashlib.sha256(str(name).encode()).hexdigest()
            path = folder / "result" / "harvest.db"
            listen_search.sync(pg, path, owner=digest, part="events", digest=digest)
    mark_copies.correct(pg, apply=True)
    now = dict(
        pg.execute("SELECT event_key,encrypted FROM radio.event WHERE kind='call'").fetchall()
    )
    return {name: {key: int(now[key]) for key in found} for name, found in keys.items()}


def test_loaded_results_get_the_same_answer(postgres, tmp_path, monkeypatch):
    recordings = {name: calls for name, (calls, _) in CASES.items()}
    found = corrected(postgres[0], tmp_path, monkeypatch, recordings)
    assert {name: [*answer.values()] for name, answer in found.items()} == {
        name: expected for name, (_, expected) in CASES.items()
    }


def invent(seed):
    """Readings of a few calls of one radio, and indications around them, at random."""
    rng = random.Random(seed)
    at = rng.choice((1.5, 1.5, 58.5))  # the later one crosses the end of a window
    offsets = (-2500, -800, -400, 0, 400, 800, 3125)
    basis = lambda: rng.choice(("onset", "elapsed", "link"))
    # A row says whether it is a burst. One from an earlier release does not.
    says = lambda burst: rng.choice(({}, {"burst": burst}))
    made = []
    for _ in range(rng.randint(1, 5)):
        more = {"time_basis": basis(), "headers": rng.randint(1, 9), **says(False)}
        if rng.random() < 0.2:
            more |= {"flag_from": at + rng.uniform(0, 4), "flag_basis": basis()}
        start = at + rng.choice((0, 0, rng.uniform(-1, 1), rng.uniform(1, 5)))
        flag = rng.choice((None, None, False, True))
        offset, slot = rng.choice(offsets), rng.choice((1, 1, 1, 2, None))
        length = rng.uniform(0.1, 6)
        # One tuning reads one call at a time in a slot.
        if any(
            (c["offset"], c["slot"]) == (offset, slot)
            and start < c["start"] + c["seconds"]
            and c["start"] < start + length
            for c in made
        ):
            continue
        parties = OTHER if offset == 800 else ("11", "22")
        made.append(call(offset, start, length, flag=flag, slot=slot, parties=parties) | more)
    for _ in range(rng.randint(0, 2)):
        near = rng.choice(made)
        edge = rng.choice((near["start"], near["start"] + near["seconds"]))
        start = max(0.1, edge + rng.uniform(-0.3, 0.3))
        kind = rng.choice(("burst", "run", "run", "window"))
        if kind == "window":
            window = loose("range", start, rng.uniform(1, 8), **says(False))
            made.append(window | {"offset": rng.choice(offsets)})
        else:
            count, gap = (1, 0) if kind == "burst" else (rng.randint(2, 6), rng.uniform(0.06, 0.9))
            run = headers(rng.choice(offsets), start, count, gap, **says(True))
            made += [{k: v for k, v in r.items() if count > 1 or k != "_link_run"} for r in run]
    return made


def test_live_and_loaded_results_agree(postgres, tmp_path, monkeypatch):
    """What the harvest decides on its own entries, and what is decided from the stored rows."""
    recordings = {seed: invent(seed) for seed in range(60)}
    live = {}
    for n, (seed, calls) in enumerate(recordings.items()):
        folder = tmp_path / f"new{seed}"
        folder.mkdir()
        live[seed] = {row[7]: row[3] for row in run(folder, monkeypatch, calls, n, 2.3)}
    found = corrected(postgres[0], tmp_path, monkeypatch, recordings, 2.3)
    assert {s: (found[s], recordings[s]) for s in live if found[s] != live[s]} == {}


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
