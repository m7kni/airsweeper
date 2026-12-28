"""Calls that were read at several tunings. Every call here is made up."""

import hashlib
import json
import random
import wave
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


def test_copy_order_after_store(postgres):
    from airsweeper.listen_replace import Event, replace_reader

    pg, _ = postgres
    pg.execute(leases.SCHEMA, prepare=False)
    replica.initialise(pg)
    rid, uid = pg.execute("""INSERT INTO recording(uid,path,start,rate)
        VALUES(gen_random_uuid(),'example','2026-01-01T00:00:00Z',48000) RETURNING id,uid""").fetchone()
    (did,) = pg.execute(
        "INSERT INTO decoder(name,version) VALUES('calls','a') RETURNING id"
    ).fetchone()

    def event(at, duration, flag):
        return Event(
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
                replace_reader(pg, rid, did, pair)
                rows = mark_copies.correct(pg).get(uid, [])
                outcomes.append([key for _, key, _, _ in rows])
            assert outcomes == ([[second.event_key]] * 2 if start == 2 else [[], []])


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


@pytest.fixture(params=[False, True], ids=["legacy", "publication"])
def publication(request, monkeypatch):
    """Exercise both the legacy correction path and current, automatic publication."""
    if not request.param:
        monkeypatch.setattr(mark_copies, "publish", lambda pg, rid: set())
    return request.param


def _receiver_inputs(pg, tmp_path, slots, spacing_ms, *, sibling=None):
    pg.execute(leases.SCHEMA, prepare=False)
    replica.initialise(pg)
    original = tmp_path / "placeholder.mp3"
    original.touch()
    for n, slot in enumerate(slots):
        path = tmp_path / f"take{n}.db"
        row = {
            "mode": "dmr",
            "frequency_hz": HZ,
            "seconds": 2,
            "source": "left",
            "recording": f"take{n}",
            "receiver": f"receiver{n}",
            "utc": f"2026-01-01T00:00:00.{n * spacing_ms:03d}Z",
            "slot": slot,
            "encrypted": n == 1,
            "status": "encrypted-skip" if n == 1 else "audio",
            "file": "" if n == 1 else original.name,
        }
        if n == 1:
            row.update(destination="group", group=True, colour=3)
        with listen_store.run(path, {}) as (db, run_id):
            listen_store.write(db, run_id, tmp_path, [("calls", row)])
            if n == 1 and sibling:
                later = dict(row, frequency_hz=HZ + 400, **sibling)
                listen_store.write(db, run_id, tmp_path, [("calls", later)])
        digest = hashlib.sha256(path.name.encode()).hexdigest()
        listen_search.sync(pg, path, owner=digest, part="events", digest=digest)
    return [uid for (uid,) in pg.execute("SELECT uid FROM recording ORDER BY id")], original


@pytest.mark.parametrize("later_ms,linked", [(180, False), (450, False), (95, True)])
def test_receiver_tuning_context(postgres, tmp_path, later_ms, linked, publication):
    from airsweeper import listen_conversations as conversations

    pg, _ = postgres
    sibling = {"utc": f"2026-01-01T00:00:00.{later_ms:03d}Z", "snr_db": 20}
    recordings, original = _receiver_inputs(pg, tmp_path, (1, 1), 90, sibling=sibling)
    parts = map(conversations._part, pg.execute(conversations._POSTGRES))
    groups = list(conversations._transmissions(parts, local=True))
    assert [[p.channel for p in group] for group in groups] == (
        [[HZ, HZ + 400]] if linked else [[HZ], [HZ + 400]]
    )
    assert pg.execute("SELECT encrypted FROM event ORDER BY t LIMIT 1").fetchone() == (
        publication and linked,
    )
    expected = {recordings[0]} if linked and not publication else set()
    assert set(mark_copies.correct(pg, recording=recordings[0])) == expected
    assert set(mark_copies.correct(pg)) == expected
    assert original.exists()


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("marked", [0, 1])
@pytest.mark.parametrize(
    "long_slot,short_slot,linked",
    [(None, 2, False), (2, None, False), (None, 1, True), (None, None, True)],
)
def test_receiver_tuning_clues(
    postgres, tmp_path, reverse, marked, long_slot, short_slot, linked, publication
):
    from airsweeper import listen_conversations as conversations

    pg, _ = postgres
    pg.execute(leases.SCHEMA, prepare=False)
    replica.initialise(pg)
    inputs = [(0, HZ, 2, long_slot), (0, HZ + 400, 1, short_slot), (1, HZ, 2, 1)]
    if reverse:
        inputs.reverse()
    local = tmp_path / "all.db"
    with listen_store.run(local, {}) as (db, run_id):
        for receiver in dict.fromkeys(item[0] for item in inputs):
            path = tmp_path / f"take{receiver}.db"
            with listen_store.run(path, {}) as (one, run_one):
                for radio, hz, seconds, slot in inputs:
                    if radio != receiver:
                        continue
                    row = {
                        "mode": "dmr",
                        "frequency_hz": hz,
                        "seconds": seconds,
                        "source": "left",
                        "recording": path.stem,
                        "receiver": f"receiver{radio}",
                        "utc": "2026-01-01T00:00:00Z",
                        "slot": slot,
                        "encrypted": radio == marked,
                        "status": "encrypted-skip" if radio == marked else "unknown",
                    }
                    listen_store.write(one, run_one, tmp_path, [("calls", row)])
                    listen_store.write(db, run_id, tmp_path, [("calls", row)])
            digest = hashlib.sha256(path.name.encode()).hexdigest()
            listen_search.sync(pg, path, owner=digest, part="events", digest=digest)
        counts = conversations.rebuild(db)
        local_flags = sorted(r[0] for r in db.execute("SELECT encrypted FROM calls"))

    target = pg.execute(
        "SELECT uid FROM recording WHERE radio=%s", (f"receiver{1 - marked}",)
    ).fetchone()[0]
    parts = map(conversations._part, pg.execute(conversations._POSTGRES))
    groups = list(conversations._transmissions(parts, local=True))
    assert (
        pg.execute(
            """SELECT bool_and(e.encrypted),bool_or(e.encrypted) FROM event e
        JOIN recording r ON r.id=e.recording_id WHERE r.uid=%s""",
            (target,),
        ).fetchone()
        == (publication and linked,) * 2
    )
    expected = {target} if linked and not publication else set()
    scoped = set(mark_copies.correct(pg, recording=target))
    full = set(mark_copies.correct(pg))
    assert scoped == full == expected
    assert [len(group) for group in groups] == ([2] if linked else [1, 1])
    assert counts["copies"] == (2 if linked else 1)
    assert local_flags == sorted(int(linked or radio == marked) for radio, *_ in inputs)


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("stored", [False, True])
def test_receiver_rebuild_retries(postgres, tmp_path, reverse, stored, publication):
    import sqlite3
    from contextlib import closing

    from airsweeper import cli, listen_conversations

    inputs = [
        (0, 0, 1, 2, False),
        (0, 180, None, 4, True),
        (1, 90, None, 2, True),
        (2, 95, 2, 2, False),
    ]
    if reverse:
        inputs.reverse()
    rows = [
        (
            "calls",
            {
                "mode": "dmr",
                "frequency_hz": HZ,
                "seconds": duration,
                "slot": slot,
                "recording": f"take{radio}",
                "receiver": f"receiver{radio}",
                "utc": f"2026-01-01T00:00:00.{ms:03d}Z",
                "encrypted": flagged,
                "status": "encrypted-skip" if flagged else "unknown",
            },
        )
        for radio, ms, slot, duration, flagged in inputs
    ]
    if stored:
        pg, _ = postgres
        pg.execute(leases.SCHEMA, prepare=False)
        replica.initialise(pg)
        for name in dict.fromkeys(row["recording"] for _, row in rows):
            path = tmp_path / f"{name}.db"
            with listen_store.run(path, {}) as (db, run_id):
                listen_store.write(
                    db, run_id, tmp_path, [item for item in rows if item[1]["recording"] == name]
                )
            digest = hashlib.sha256(path.name.encode()).hexdigest()
            listen_search.sync(pg, path, owner=digest, part="events", digest=digest)
        if publication:
            assert pg.execute("""SELECT fields->'_receiver_available' FROM event
                ORDER BY t LIMIT 1""").fetchone() == (False,)
        snapshots = []
        for _ in range(3):
            mark_copies.correct(pg, apply=True)
            listen_conversations.rebuild(pg, replica=True)
            snapshots.append(
                pg.execute("""SELECT e.encrypted,m.copy_of,m.conversation FROM event e
                JOIN conversation_members m ON m.call=e.id ORDER BY e.t""").fetchall()
            )
    else:
        path = tmp_path / "local.db"
        with listen_store.run(path, {}) as (db, run_id):
            listen_store.write(db, run_id, tmp_path, rows)
        snapshots = []
        for attempt in range(3):
            if attempt:
                assert cli.main(["listen", "conversations", "--database", str(path)]) == 0
            with closing(sqlite3.connect(path)) as db:
                snapshots.append(
                    db.execute("""SELECT c.encrypted,m.copy_of,m.conversation FROM calls c
                    JOIN conversation_members m ON m.call=c.id ORDER BY c.utc""").fetchall()
                )
    assert [[bool(row[0]) for row in snapshot] for snapshot in snapshots] == [
        # When the last receiver arrives first, its match was already published
        # before the earlier slot became known. A different receiver cannot undo it.
        [True, True, bool(stored and publication and reverse), True]
    ] * 3
    assert snapshots[0] == snapshots[1] == snapshots[2]
    if not stored:
        pg, _ = postgres
        listen_search.initialise(pg)
        for _ in range(2):
            listen_search.sync(pg, path)
            assert pg.execute("""SELECT e.encrypted,c.mp3 FROM event e
                JOIN call c ON c.event_id=e.id ORDER BY e.t""").fetchall() == [
                (True, None),
                (True, None),
                (False, None),
                (True, None),
            ]


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("stored", [False, True])
def test_receiver_bundle_order(postgres, tmp_path, reverse, stored):
    import sqlite3
    from contextlib import closing

    from airsweeper import cli

    pg, _ = postgres
    if stored:
        pg.execute(leases.SCHEMA, prepare=False)
        replica.initialise(pg)
    local = tmp_path / "all.db"
    for name in ("one", "two"):
        (tmp_path / name).mkdir(mode=0o700)
    original = tmp_path / "one" / "placeholder.mp3"
    original.touch()

    def load(name, batch):
        folder = tmp_path / name
        flagged = name == "two" and batch == 1
        available = name == "one" and batch < 3
        row = {
            "mode": "dmr",
            "frequency_hz": HZ,
            "seconds": 2,
            "slot": 1,
            "receiver": name,
            "recording": name,
            "event_index": 0,
            "utc": "2026-01-01T00:00:00Z",
            "encrypted": flagged,
            "status": "encrypted-skip" if flagged else "audio" if available else "unknown",
            "file": original.name if available else "",
            "snr_db": batch,
        }
        (folder / "calls.jsonl").write_text(json.dumps(row) + "\n")
        # Each independently read batch is sealed in its own worker bundle.
        path = folder / f"receiver-{batch}.db" if stored else local
        assert cli.main(["listen", "import", str(folder), "--database", str(path)]) == 0
        if stored:
            owner = hashlib.sha256(name.encode()).hexdigest()
            digest = hashlib.sha256(f"{name}:{batch}".encode()).hexdigest()
            listen_search.sync(pg, path, owner=owner, part="events", digest=digest)
            # A reader can see the committed batch before a separate refresh.
            published = snapshot()
            assert not pg.execute("""SELECT FROM event e JOIN call c ON c.event_id=e.id
                WHERE e.encrypted AND (c.mp3 IS NOT NULL OR e.fields ?| ARRAY['file','mp3'])""").fetchall()
            replica.refresh(pg, None)
            assert snapshot() == published

    def snapshot():
        if stored:
            return pg.execute("""SELECT r.radio,e.encrypted,c.mp3 IS NULL FROM event e
                JOIN call c ON c.event_id=e.id JOIN recording r ON r.id=e.recording_id
                ORDER BY r.radio""").fetchall()
        with closing(sqlite3.connect(local)) as db:
            return db.execute("""SELECT r.radio,c.encrypted,c.mp3 IS NULL FROM calls c
                JOIN recordings r ON r.id=c.recording ORDER BY r.radio""").fetchall()

    order = ("two", "one") if reverse else ("one", "two")
    results = []
    for _ in range(2):
        for name in order:
            load(name, 1)
        results.append(snapshot())
    load("one", 2)
    results.append(snapshot())
    load("two", 2)
    results.append(snapshot())
    assert original.exists()
    both = [("one", True, True), ("two", True, True)]
    assert results == [both, both, both, [("one", True, True), ("two", False, True)]]
    # Replay the same published batch, then replace that observation itself.
    if stored:
        load("one", 2)
        assert snapshot() == results[-1]
    load("one", 3)
    assert snapshot() == [("one", False, True), ("two", False, True)]


def test_call_group_context_across_receivers(postgres, tmp_path, publication):
    pg, _ = postgres
    recordings, original = _receiver_inputs(pg, tmp_path, (1, None, 2), 90)
    assert mark_copies.correct(pg, recording=recordings[2]) == {}
    expected = set() if publication else {recordings[0]}
    assert set(mark_copies.correct(pg)) == expected
    assert set(mark_copies.correct(pg, apply=True)) == expected
    assert pg.execute("""SELECT encrypted,mp3 IS NULL FROM event
        JOIN call ON call.event_id=event.id ORDER BY event.t""").fetchall() == [
        (True, True),
        (True, True),
        (False, False),
    ]
    assert original.exists()


def test_call_group_context_across_slots(tmp_path):
    from airsweeper.listen.decoder import Dsd
    from airsweeper.listen.sync import Transmission

    folder = tmp_path / "calls"
    folder.mkdir()
    files = [folder / f"{n}_TGT_1_SRC_2.wav" for n in range(3)]
    for path in files:
        with wave.open(str(path), "wb") as wav:
            wav.setparams((1, 2, 8000, 0, "NONE", ""))
            wav.writeframes(bytes(16000))
    (tmp_path / "diagnostics").write_text(
        "SLOT 1 TGT=1 SRC=2\nSLOT 2 TGT=1 SRC=2\nSLOT 2 TGT=1 SRC=2"
    )
    (tmp_path / "events").write_text("TGT: 1; SRC: 2; ENC; Slot 2;")
    calls, _ = Dsd().read(tmp_path, Transmission(0, 8 * RATE, 0, "dmr"))
    assert [path.exists() for path in files] == [True, True, True]
    assert [c.wav for c in calls] == [*files, None]
    assert [c.slot for c in calls] == [1, 2, 2, 2]
    assert calls[-1].encrypted and calls[-1].basis == "range"


def test_stored_receiver_copies(postgres, tmp_path, publication):
    """The same four generated receptions as the local conversation rebuild."""
    pg, _ = postgres
    recordings, original = _receiver_inputs(pg, tmp_path, (None, 1, 1, 2), 10)

    def state():
        return pg.execute("""SELECT e.encrypted,c.status,c.mp3 FROM event e
            JOIN call c ON c.event_id=e.id ORDER BY e.id""").fetchall()

    before = state()
    if publication:
        assert pg.execute("""SELECT fields->'_receiver_available' FROM event
            ORDER BY t""").fetchall() == [(True,), (None,), (True,), (None,)]
        assert before[:3] == [(True, "encrypted-skip", None)] * 3
        assert before[3][0] is False and before[3][2]
    assert set(mark_copies.correct(pg)) == (
        set() if publication else {recordings[0], recordings[2]}
    )
    assert state() == before
    mark_copies.correct(pg, apply=True, recording=recordings[0])
    assert state() == [before[1], *before[1:]]
    mark_copies.correct(pg, apply=True)
    assert state() == [before[1]] * 3 + [before[3]]
    assert not mark_copies.correct(pg, apply=True)
    with pytest.raises(leases.PlanError, match="only a clear confirmation"):
        mark_copies.correct(pg, apply=True, undo=True)
    assert state() == [before[1]] * 3 + [before[3]]
    assert pg.execute("SELECT count(*) FROM encrypted_copy WHERE mp3 IS NOT NULL").fetchone() == (
        0,
    )
    assert original.exists()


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
