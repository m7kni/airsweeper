"""Recordings, their states, gaps and jobs through HTTP and a real database. All rows are invented."""

from __future__ import annotations

import json
import shutil
import socket
from collections.abc import Iterator
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, available_timezones

import pytest
from psycopg import AsyncCursor
from starlette.testclient import TestClient

from airsweeper import listen_search, listen_store
from airsweeper.config import load as load_config
from airsweeper.harvest import move_schema
from airsweeper.viewer import create_app
from airsweeper.viewer.settings import resolve
from tests.viewer import data
from tests.viewer.test_edits import World, change, digest, world

pytest_plugins = ["tests.test_listen_search"]
__all__ = ["world"]

PLAN = "ab" * 32
STORED = "/invented/results"
ONE, TWO = "EX-Receiver-1", "EX-Receiver-2"
EVENING = datetime(2025, 10, 25, 20, tzinfo=UTC)
MINUTE = timedelta(minutes=1)
ROOTS = f"""
[viewer.roots.audio]
prefix = "{STORED}"
folder = "share"
"""


def at(minutes: float) -> str:
    return (EVENING + minutes * MINUTE).isoformat().replace("+00:00", "Z")


class Night:
    """Recordings that a shared harvest loaded, each with its job, and a viewer."""

    def __init__(self, world: World) -> None:
        self.world, self.pg = world, world.pg
        self.uids: dict[str, str] = {}
        self.names: dict[str, str] = {}
        world.config.write_text(world.config.read_text() + ROOTS)
        settings = resolve(load_config(world.config).viewer, world.folder)
        client = TestClient(create_app(settings), "http://localhost")
        client.headers["origin"] = "http://localhost"
        client.__enter__()
        world.clients.append(client)
        self.client = client

    def job(self, number: int, state: str = "done", **more: Any) -> None:
        row = {
            "plan": PLAN,
            "ordinal": number,
            "cost": 1,
            "memory_mib": 1,
            "threads": 1,
            "state": state,
        }
        if state == "done":
            row |= {"digest": digest(str(number)), "loaded": EVENING}
        if state == "running":
            row["expires"] = datetime.now(UTC) + timedelta(hours=1)
        row |= more
        self.pg.execute(
            "INSERT INTO radio.harvest_plan(plan) VALUES(%s) ON CONFLICT DO NOTHING", (row["plan"],)
        )
        marks = ",".join(["%s"] * len(row))
        self.pg.execute(
            f"INSERT INTO radio.harvest_job({','.join(row)}) VALUES({marks})", list(row.values())
        )

    def record(
        self,
        name: str,
        start: float,
        minutes: int = 10,
        receiver: str = ONE,
        centre: int = data.PAGER,
        texts: int = 0,
        calls: tuple[dict[str, Any], ...] = (),
        **job: Any,
    ) -> str:
        """Load one recording. "start" is in minutes after the evening began."""
        number = len(self.uids) + 1
        made = data.Recording(name, receiver, EVENING + start * MINUTE, centre, minutes)
        who = {"role": "sender", "scheme": "example", "value": f"EX-{name}"}
        for i in range(texts):
            made.heard("example", 1 + i, decoded={"text": f"{name} {i}"}, parties=[who])
        for i, call in enumerate(calls):
            made.add("calls", "dmr", 30 + i, 0, seconds=1, **{"status": "audio", **call})
        path = self.world.folder / f"{name}.db"
        with listen_store.run(path, {}) as (db, run):
            listen_store.insert(db, run, data.AUDIO, made.rows, made.source)
            if not made.rows:  # a pass that found nothing still names its recording
                with db:
                    listen_store.replace(
                        db,
                        run,
                        data.AUDIO,
                        [],
                        made.source,
                        frequency_hz=centre,
                        decoder="example-pager",
                        generation=1,
                    )
        owner = digest(f"recording:{PLAN}:{number}")
        listen_search.sync(self.pg, path, owner=owner, part="events", digest=digest(name))
        self.job(number, **job)
        self.uids[name] = made.source["uid"][:32]
        self.names[self.uids[name]] = name
        return self.uids[name]

    def searched(self, name: str, decoder: str, minutes: dict[int, str], channels: int = 1) -> None:
        """Note what one decoder searched, and with which result in each minute."""
        self.pg.execute(
            "INSERT INTO radio.decoder(name,version) VALUES(%s,'7') ON CONFLICT DO NOTHING",
            (decoder,),
        )
        [(rid, did)] = self.pg.execute(
            """SELECT r.id,d.id FROM radio.recording r,radio.decoder d
            WHERE r.uid=%s AND d.name=%s ORDER BY d.id DESC LIMIT 1""",
            (self.uids[name], decoder),
        ).fetchall()
        for channel in range(channels):
            key = (rid, 100 + channel, 12_500, did)
            self.pg.execute(
                """INSERT INTO radio.reading(recording_id,freq_hz,width_hz,decoder_id,generation,refused)
                VALUES(%s,%s,%s,%s,1,0)""",
                key,
            )
            for minute, state in minutes.items():
                self.pg.execute(
                    """INSERT INTO radio.reading_minute(recording_id,freq_hz,width_hz,decoder_id,minute,state)
                    VALUES(%s,%s,%s,%s,%s,%s)""",
                    (*key, minute, state),
                )

    def plan(
        self, receiver: str, start: float, end: float, centre: int | None = data.PAGER
    ) -> None:
        low, high = (centre - 10**6, centre + 10**6) if centre else (None, None)
        self.pg.execute(
            "INSERT INTO viewer_derived.plan VALUES(%s,%s,%s,%s,%s)",
            (receiver, EVENING + start * MINUTE, EVENING + end * MINUTE, low, high),
        )

    def get(self, path: str, status: int = 200, **query: Any) -> Any:
        reply = self.client.get("/api/v1/recordings" + path, params=query)
        assert reply.status_code == status, reply.text
        for private in ("/invented", str(self.world.folder), PLAN, ".mp3", ".iq"):
            assert private not in reply.text, private
        return reply.json()

    def found(self, **query: Any) -> list[str]:
        return [self.names[row["recording"]] for row in self.get("", **query)["recordings"]]


@pytest.fixture
def night(world: World) -> Iterator[Night]:
    yield Night(world)


def test_latest_night_reply(night: Night) -> None:
    path = "/recordings/latest-night"
    document = night.client.get("/api/v1/openapi.json").json()
    operation = document["paths"]["/api/v1" + path]["get"]
    required = {p["name"] for p in operation["parameters"] if p["in"] == "query" and p["required"]}
    assert required == {"last", "zone"}, "The latest-night contract must describe last and zone"

    # Pick a zone by offset rather than tying the recordings to a place. These nights run
    # from 12:00 to 03:00 UTC after rounding out a local 18:00 to 08:00 night.
    offset = timedelta(hours=5, minutes=45)
    zone = next(
        key
        for key in sorted(available_timezones())
        if EVENING.astimezone(ZoneInfo(key)).utcoffset() == offset
    )
    last = "2025-10-25"
    route = "/latest-night"
    assert night.get(route, last=last, zone=zone) == {"night": None}
    assert night.get(route, 400, zone=zone)["error"]["code"] == "bad_date"
    assert night.get(route, 400, last=last, zone="not-a-zone")["error"]["code"] == "bad_zone"

    night.record("ends-at-start", -490)  # 11:50 to 12:00 UTC
    night.record("starts-at-end", 420)  # next day at 03:00 UTC
    assert night.get(route, last=last, zone=zone) == {"night": None}
    night.record("rounded-evening", -475)  # 12:05 UTC, before 18:00 locally
    assert night.get(route, last=last, zone=zone) == {"night": "2025-10-25"}
    night.record("rounded-morning", 1840)  # two days later at 02:40 UTC, after 08:00 locally
    assert night.get(route, last="2025-10-26", zone=zone) == {"night": "2025-10-26"}
    assert night.get(route, last=last, zone=zone) == {"night": "2025-10-25"}


def test_each_state(night: Night) -> None:
    night.record("heard", 0, texts=2)
    night.record("silent", 10)
    night.searched("silent", "example-pager", {0: "empty", 1: "empty"})
    night.record("skipped", 20)
    night.searched("skipped", "example-pager", {0: "skipped"})
    night.record("unknown", 30)
    night.record("failed", 40, texts=1, state="error", error="ValueError")
    night.record("waiting", 50, loaded=None)
    night.record("refused", 60, loaded=None, load_error="OSError")
    night.record("older", 70)
    night.pg.execute(
        """UPDATE radio.harvest_source SET loader=1 WHERE recording_id=
        (SELECT id FROM radio.recording WHERE uid=%s)""",
        (night.uids["older"],),
    )
    night.record("crashed", 80)
    night.pg.execute(
        """UPDATE radio.import_run SET details=details||'{"result":"failed"}' WHERE source=
        (SELECT source FROM radio.harvest_source h JOIN radio.recording r ON r.id=h.recording_id
            WHERE r.uid=%s)""",
        (night.uids["crashed"],),
    )
    states = {night.names[r["recording"]]: r["states"] for r in night.get("")["recordings"]}
    assert states == {
        "heard": ["heard"],
        "silent": ["silent"],
        "skipped": ["unknown"],  # nothing was searched, so it cannot be called silent
        "unknown": ["unknown"],
        "failed": ["failed", "heard"],
        "waiting": ["waiting"],
        "refused": ["import_failed"],
        "older": ["waiting"],
        "crashed": ["failed"],
    }
    for state in ("heard", "silent", "unknown", "failed", "import_failed", "waiting"):
        wanted = [name for name, own in states.items() if state in own]
        assert night.found(state=state) == wanted, state
    assert night.get("", 400, state="missed")["error"]["code"] == "bad_state"


def test_filters_and_pages(night: Night) -> None:
    night.record("short", 0, minutes=2)
    night.record("long", 0, minutes=60, receiver=TWO, centre=data.TRUNKED)
    night.record("middle", 100, minutes=20, centre=data.SENSOR)
    night.pg.execute(
        "UPDATE radio.recording SET stage='EX second',rate=1000000 WHERE uid=%s",
        (night.uids["middle"],),
    )
    night.record("open", 200)
    night.pg.execute("UPDATE radio.recording SET seconds=NULL WHERE uid=%s", (night.uids["open"],))

    everything = night.found()
    assert everything[:2] == ["open", "middle"] and set(everything[2:]) == {"short", "long"}
    assert night.found(**{"from": at(30), "to": at(100)}) == ["long"]  # it was still running
    assert night.found(**{"from": "2025-10-25T22:40:00+01:00"}) == ["open", "middle"]
    # One that ends as the time begins is outside it. One without a length is inside from its start.
    assert night.found(**{"from": at(120)}) == ["open"]
    assert night.found(**{"from": at(200)}) == ["open"]
    timeline = night.get("/timeline", **{"from": at(120), "to": at(240)})
    assert [night.names[r["recording"]] for r in timeline["recordings"]] == ["open"]
    assert night.found(min_seconds=1200) == ["middle", "long"]
    assert night.found(max_seconds=120) == ["short"]
    assert night.found(low=data.SENSOR, high=data.TRUNKED) == ["middle", "long"]
    assert night.found(rate=1_000_000) == night.found(stage="EX second") == ["middle"]
    assert night.found(receiver=TWO) == ["long"]
    assert night.found(receiver=TWO, max_seconds=120) == []
    choices = night.get("/choices")
    assert (choices["receivers"], choices["stages"]) == ([ONE, TWO], ["EX second"])
    assert choices["rates"] == [1_000_000, data.RATE]

    # One at a time, two of them with the same start. One goes and a newer one comes meanwhile.
    seen, after = [], None
    for turn in range(10):
        page = night.get("", limit=1, **({"after": after} if after else {}))
        seen += [night.names[row["recording"]] for row in page["recordings"]]
        after = page["after"]
        if turn == 0:
            night.pg.execute("DELETE FROM radio.recording WHERE uid=%s", (night.uids["open"],))
            night.record("newer", 300)
        if not after:
            break
    assert seen == everything
    night.get("/" + night.uids["open"], 404)

    for query, code in (
        ({"recever": ONE}, "bad_filter"),
        ({"receiver": [ONE, TWO]}, "bad_filter"),
        ({"from": "2025-10-25T20:00"}, "bad_time"),
        ({"rate": "-1"}, "bad_number"),
        ({"after": "x_y"}, "bad_place"),
        ({"receiver": "\0"}, "bad_value"),
    ):
        assert night.get("", 400, **query)["error"]["code"] == code, query


def test_filtered_timeline(night: Night) -> None:
    wanted = night.record("wanted", 0, centre=data.PAGER)
    night.record("near", 10, centre=data.PAGER + 1000)  # same band, different centre
    night.record("short", 20, minutes=1)
    night.record("other", 30, receiver=TWO)
    night.plan(ONE, 0, 40)
    filters = {
        "from": at(0),
        "to": at(40),
        "receiver": ONE,
        "low": data.PAGER,
        "high": data.PAGER,
        "min_seconds": 300,
    }
    timeline = night.get("/timeline", 200, **filters)
    assert [r["recording"] for r in timeline["recordings"]] == [wanted]
    assert not any(row["gaps"] for row in timeline["receivers"])  # filtered out is not missing
    assert night.get("/timeline", 200, **filters, state="heard")["recordings"] == []


@pytest.mark.parametrize(
    "bounds",
    [{"from": at(1), "to": at(0)}, {"min_seconds": 10, "max_seconds": 2}, {"low": 2, "high": 1}],
)
def test_impossible_ranges(night: Night, bounds: dict[str, Any]) -> None:
    night.get("", 400, **bounds)


def test_plans_gaps_and_overlaps(night: Night) -> None:
    night.plan(ONE, 0, 60)
    night.plan(ONE, 60, 90, None)
    night.plan(TWO, 100, 120)
    night.record("late", 5, minutes=20)  # planned from 0, and it stopped early
    night.record("other", 15, minutes=20, receiver=TWO)  # the band of the plan, another receiver
    night.record("extra", 70, minutes=10)
    night.record("after", 95, minutes=5)
    night.record("elsewhere", 105, minutes=5, receiver=TWO, centre=data.TRUNKED)

    def gaps() -> dict[str, list[tuple[str, str, str]]]:
        reply = night.get("/timeline", **{"from": at(0), "to": at(120)})
        return {
            row["receiver"]: [(g["state"], g["start"], g["end"]) for g in row["gaps"]]
            for row in reply["receivers"]
        }

    def times(state: str, start: float, end: float) -> tuple[str, str, str]:
        long = lambda minutes: at(minutes).replace("Z", ".000000Z")
        return state, long(start), long(end)

    expected = {
        ONE: [
            times("not_recorded", 0, 5),
            times("not_recorded", 25, 60),
            times("idle", 60, 70),
            times("idle", 80, 90),
            times("unknown", 90, 95),
            times("unknown", 100, 120),
        ],
        TWO: [
            times("unknown", 0, 15),
            times("unknown", 35, 100),
            times("not_recorded", 100, 105),
            times("not_recorded", 110, 120),
        ],
    }
    assert gaps() == expected
    reply = night.get("/timeline", **{"from": at(0), "to": at(120)})
    assert [(o["start"], o["end"]) for o in reply["overlaps"]] == [times("", 15, 25)[1:]]
    plans = {night.names[r["recording"]]: r["plan"] for r in reply["recordings"]}
    assert {name: plan["state"] for name, plan in plans.items()} == {
        "late": "planned",
        "other": "planned",
        "extra": "not_planned",
        "after": "unknown",
        "elsewhere": "planned",
    }
    assert plans["late"]["start"] == times("", 0, 60)[1]
    assert (plans["other"]["receiver"], plans["elsewhere"]["receiver"]) == (ONE, TWO)
    assert "missed" not in json.dumps(reply)

    # A recording that was never imported could be the one that seems to be missing.
    night.job(99, "error", error="ValueError")
    states = {state for own in gaps().values() for state, *_ in own}
    assert states == {"not_loaded", "idle", "unknown"}

    night.pg.execute("DROP TABLE viewer_derived.plan")
    assert {state for own in gaps().values() for state, *_ in own} == {"unknown"}
    assert night.get("")["recordings"][0]["plan"] == {"state": "unknown"}

    soon = datetime.now(UTC) + timedelta(days=1)
    future = night.get("/timeline", **{"from": soon.isoformat(), "to": (soon + MINUTE).isoformat()})
    assert not any(row["gaps"] for row in future["receivers"])
    too_long = night.get("/timeline", 400, **{"from": at(0), "to": "2025-12-25T20:00Z"})
    assert too_long["error"]["code"] == "too_long"


def test_one_recording(night: Night) -> None:
    night.record("one", 0, minutes=3, texts=4, state="error", node="ex-node", error="/invented/x")
    night.searched("one", "example-example", {0: "found", 1: "skipped", 2: "empty"}, channels=2)
    night.searched("one", "example-quiet", {0: "empty", 1: "empty"})
    capture = {
        "file": "/invented/one.iq",
        "gain": 20.5,
        "pass_name": "EX pass",
        "usable_hz": 2_000_000,
        "gaps": [[10, data.RATE], [20, data.RATE // 2]],
    }
    night.pg.execute(
        "UPDATE radio.recording SET setup=%s,seconds=150", (json.dumps({"capture": capture}),)
    )
    one = night.get("/" + night.uids["one"])
    assert (one["start"], one["seconds"], one["rate"], one["rows"]) == (
        at(0).replace("Z", ".000000Z"),
        150,
        data.RATE,
        4,
    )
    assert (one["low_hz"], one["high_hz"]) == (data.PAGER - 10**6, data.PAGER + 10**6)
    assert (one["settings"]["gain"], one["settings"]["pass_name"]) == (20.5, "EX pass")
    assert (one["settings"]["breaks"], one["settings"]["lost_seconds"]) == (2, 1.5)
    decoders = {(d["name"], d["version"]): d for d in one["decoders"]}
    read, quiet = decoders["example-example", "7"], decoders["example-quiet", "7"]
    assert decoders["example-example", "1"]["rows"] == 4
    assert decoders["example-example", "1"]["searched"] is None  # nothing says what it searched
    assert (read["channels"], read["searched"], read["searched_seconds"]) == (
        2,
        [[0, 60], [120, 150]],
        90,
    )
    assert read["found"] == [[0, 60]]
    assert (quiet["rows"], quiet["searched"]) == (0, [[0, 120]])
    assert one["job"]["technical"] == {"worker": "ex-node", "error": "Other", "import_error": None}
    assert one["runs"][0]["result"] == "ok"
    assert night.get("/xyz", 400)["error"]["code"] == "bad_recording"


def test_recording_statistics(night: Night) -> None:
    first = night.record("first", 0, minutes=3)
    second = night.record("second", 10, minutes=3)
    night.searched("first", "example-metrics", {0: "found", 1: "empty", 2: "skipped"}, channels=2)
    night.searched("second", "example-metrics", {0: "empty", 2: "skipped"})
    night.pg.execute(
        """UPDATE radio.reading_minute m SET
        passed=CASE WHEN r.uid=%s AND minute=0 THEN 2 END,
        failed=CASE WHEN minute=0 THEN 1 END,
        checked_words=CASE WHEN minute=0 THEN 8 END,
        frames=CASE WHEN r.uid=%s AND minute=0 THEN 3 END,
        peak_db=CASE WHEN r.uid=%s THEN -20 ELSE -40+freq_hz-100 END
        FROM radio.recording r WHERE r.id=m.recording_id AND state<>'skipped'""",
        (first, first, second),
    )
    one = night.get("/" + first)
    [read] = [d for d in one["decoders"] if d["name"] == "example-metrics"]
    assert read.get("passed") == 4, "Recording detail is missing measured decoder yield"
    assert (read["failed"], read["checked_words"], read["frames"], read["peak_db"]) == (
        2,
        16,
        6,
        -39,
    )
    assert (read["skipped_minutes"], read["found"]) == (1, [[0, 60]])
    [summary] = night.get("/decoders")["decoders"]
    assert (summary["name"], summary["version"], summary["recordings"]) == (
        "example-metrics",
        "7",
        2,
    )
    assert (summary["passed"], summary["failed"], summary["error_rate"], summary["peak_db"]) == (
        4,
        3,
        3 / 7,
        -20,
    )
    assert (summary["checked_words"], summary["frames"], summary["skipped_minutes"]) == (24, 6, 2)
    assert (summary["recording"], summary["found"]) == (first, [[0, 60]])

    # A non-published copy of the same recording must not double the counts.
    night.pg.execute(
        """WITH selected AS (
        INSERT INTO viewer_derived.clip_set (recording,plan,ordinal,published,attempt,clips,state)
        VALUES (%s,'invented',1,true,1,1,'available'),(%s,'invented',2,false,1,0,'available')
        RETURNING id,ordinal
    ), cuts AS (
        INSERT INTO viewer_derived.clip
        (set_id,key,first,samples,centre_hz,width_hz,rate_hz,stored,scale,start,bytes,sha256,meta_sha256,state,seen)
        SELECT id,'cut',0,12000,100000000,24000,48000,12000,1,now(),48000,'hash','meta','available',1
        FROM selected WHERE ordinal=1
    ), picture AS (
        INSERT INTO viewer_derived.spectrum
        (set_id,low_hz,high_hz,seconds,levels,bytes,index_bytes,sha256,index_sha256,state,seen)
        SELECT id,99000000,101000000,180,'[]',2000,100,'hash','index','available',1 FROM selected
    ) INSERT INTO viewer_derived.clip_skip (set_id,kind,protocol,freq_hz,detail,short,items)
      SELECT id,'call','example',100000000,'/invented/hidden.iq',reason,n
      FROM selected, (VALUES ('weak',2),('weak',3),('encrypted',4),('unknown',1)) AS counts(reason,n)
      WHERE ordinal=1""",
        (first, first),
    )
    wanted = {
        "clips": {
            "state": "available",
            "published": True,
            "bytes": 48000,
            "count": 1,
            "available": 1,
            "skipped": {"weak": 5, "encrypted": 4, "other": 1},
        },
        "spectrum": {"state": "available", "published": True, "bytes": 2100},
    }
    assert night.get("/" + first)["coverage"] == wanted
    [other, listed] = night.get("", coverage="1")["recordings"]
    assert listed["coverage"] == wanted
    assert other["coverage"] == {"clips": None, "spectrum": None}
    assert "coverage" not in night.get("")["recordings"][0]
    assert night.client.get("/api/v1/health").json()["clips"]["clips"] == 1


def test_recording_archive_picker(night: Night) -> None:
    oldest = night.record("old-spectrum", 0, minutes=8, receiver="EX-Archive-A", centre=81_000_000)
    newer = night.record("new-spectrum", 1, minutes=3, receiver="EX-Archive-B", centre=81_000_000)
    broken = night.record("broken-spectrum", 2, receiver="EX-Archive-C", centre=82_000_000)
    no_band = night.record("no-band", 3, receiver="EX-Archive-D")
    night.pg.execute("UPDATE radio.recording SET centre_hz=NULL WHERE uid=%s", (no_band,))
    night.pg.execute(
        """INSERT INTO radio.recording (uid,path,radio,start,seconds,centre_hz,rate)
        SELECT md5('invented archive '||i)::uuid,'/invented/archive/'||i,'EX-Other',
            %s+i*interval '1 minute',60,80000000,48000 FROM generate_series(10,50) s(i)""",
        (EVENING,),
    )
    night.pg.execute(
        """WITH sets AS (
            INSERT INTO viewer_derived.clip_set (recording,plan,ordinal,published,attempt,clips,state)
            VALUES (%s,'invented',1,true,1,1,'available'),(%s,'invented',2,true,1,0,'available'),
                (%s,'invented',3,true,1,0,'available'),(%s,'invented',4,false,1,1,'available')
            RETURNING id,ordinal
        ), cuts AS (
            INSERT INTO viewer_derived.clip
            (set_id,key,first,samples,centre_hz,width_hz,rate_hz,stored,scale,start,bytes,sha256,meta_sha256,state,seen)
            SELECT id,'cut',0,12000,81000000,24000,48000,12000,1,now(),48000,'hash','meta','available',1
            FROM sets WHERE ordinal IN (1,4)
        ) INSERT INTO viewer_derived.spectrum
            (set_id,low_hz,high_hz,seconds,levels,bytes,index_bytes,sha256,index_sha256,state,seen)
        SELECT id,80900000,81100000,180,'[]',2000,100,'hash','index',
            CASE WHEN ordinal=3 THEN 'changed' ELSE 'available' END,1 FROM sets""",
        (oldest, newer, broken, broken),
    )
    url = "/api/v1/recordings"
    filters = {"q": "ex-archive", "has_spectrum": "1", "sort": "frequency", "limit": 1}
    reply = night.client.get(url, params=filters)
    assert reply.status_code == 200, "archive controls must be applied before paging"
    page = reply.json()
    assert [row["recording"] for row in page["recordings"]] == [oldest]
    assert page["after"]
    next_page = night.get("", 200, **filters, after=page["after"])
    assert [row["recording"] for row in next_page["recordings"]] == [newer]
    assert next_page["after"] is None
    assert night.get("", 400, sort="longest", after=page["after"])["error"]["code"] == "bad_place"

    def recordings(**params: Any) -> list[str]:
        return [row["recording"] for row in night.get("", **params)["recordings"]]

    assert recordings(q="81 MHz", has_clips="1", has_spectrum="1") == [oldest]
    assert recordings(q="81000000 Hz", has_clips="0", has_spectrum="1") == [newer]
    assert recordings(q="EX-Archive", has_clips="0", has_spectrum="0") == [no_band, broken]
    assert recordings(q="EX-Archive", sort="frequency") == [oldest, newer, broken, no_band]
    assert recordings(q="EX-Archive", sort="oldest") == [oldest, newer, broken, no_band]
    long = night.get("", q="EX-Archive", sort="longest", limit=2)
    assert [row["recording"] for row in long["recordings"]] == [broken, no_band]
    assert recordings(q="EX-Archive", sort="longest", after=long["after"]) == [oldest, newer]
    assert recordings(q=oldest) == [oldest]
    assert recordings(q="2025-10-25", limit=1) == recordings(limit=1)
    assert recordings(q="%") == []
    assert "coverage" not in page["recordings"][0]
    assert (
        night.get("", q=oldest, coverage="1")["recordings"][0]["coverage"]["clips"]["available"]
        == 1
    )
    for bad in ({"sort": "unrecognised"}, {"has_spectrum": "yes"}, {"q": "x" * 101}):
        assert night.get("", 400, **bad)["error"]["code"] == "bad_filter"


def test_recording_archive_seeks_sparse_media(
    night: Night, monkeypatch: pytest.MonkeyPatch
) -> None:
    old = night.record("old-retained-spectrum", 0)
    night.pg.execute(
        """INSERT INTO radio.recording (uid,path,start,seconds)
        SELECT md5('invented sparse archive '||i)::uuid,'/invented/sparse/'||i,
            %s+i*interval '1 minute',60 FROM generate_series(1,16000) s(i)""",
        (EVENING,),
    )
    night.pg.execute(
        """WITH saved AS (
            INSERT INTO viewer_derived.clip_set (recording,plan,ordinal,published,attempt,state)
            VALUES(%s,'invented sparse archive',1,true,1,'available') RETURNING id
        ) INSERT INTO viewer_derived.spectrum
            (set_id,low_hz,high_hz,seconds,levels,bytes,index_bytes,sha256,index_sha256,state,seen)
        SELECT id,80900000,81100000,180,'[]',2000,100,'hash','index','available',1 FROM saved""",
        (old,),
    )
    night.pg.execute(
        "ANALYZE radio.recording; ANALYZE viewer_derived.clip_set; ANALYZE viewer_derived.spectrum"
    )
    execute = AsyncCursor.execute
    scans = []

    async def explain(cursor, query, *args, **kwargs):
        if (
            isinstance(query, bytes)
            and b"FROM radio.recording" in query
            and b"viewer_derived.spectrum" in query
        ):
            async with cursor.connection.cursor() as probe:
                await execute(
                    probe, b"EXPLAIN (ANALYZE, TIMING OFF, FORMAT JSON) " + query, *args, **kwargs
                )
                [[report]] = await probe.fetchall()
                nodes = [report[0]["Plan"]]
                for node in nodes:
                    nodes.extend(node.get("Plans", ()))
                    if node.get("Relation Name") == "recording":
                        scans.append(
                            (
                                node["Node Type"],
                                node["Actual Rows"] * node["Actual Loops"],
                                bool(node.get("Index Cond")),
                            )
                        )
        return await execute(cursor, query, *args, **kwargs)

    monkeypatch.setattr(AsyncCursor, "execute", explain)
    [row] = night.get("", has_spectrum="1", coverage="1", limit=1)["recordings"]
    assert row["recording"] == old and row["coverage"]["spectrum"]["state"] == "available"
    assert scans and all("Index" in kind and rows == 1 and seek for kind, rows, seek in scans), (
        scans
    )


def test_decoder_health_bounded_archive(night: Night, monkeypatch: pytest.MonkeyPatch) -> None:
    old = night.record("old-metrics", 0, minutes=250)
    recent = night.record("recent-metrics", 300, minutes=250)
    decoder = "example-metrics"
    night.searched("old-metrics", decoder, {})
    night.searched("recent-metrics", decoder, {}, channels=160)
    pg = night.pg
    pg.execute(
        """INSERT INTO radio.reading_minute
            (recording_id,freq_hz,width_hz,decoder_id,minute,state,passed,failed)
        SELECT r.recording_id,r.freq_hz,r.width_hz,r.decoder_id,m,
            CASE WHEN r.freq_hz=100 THEN 'found' ELSE 'skipped' END,
            CASE WHEN p.uid=%s THEN 100 ELSE 1 END,0
        FROM radio.reading r JOIN radio.recording p ON p.id=r.recording_id
        CROSS JOIN generate_series(0,249) m WHERE p.uid IN (%s,%s)""",
        (old, recent, old),
    )
    pg.execute("ANALYZE radio.reading_minute")
    execute = AsyncCursor.execute
    scans: list[tuple[str, int, bool]] = []

    async def explain(cursor, query, *args, **kwargs):
        if isinstance(query, bytes) and b"FROM radio.reading_minute" in query:
            async with cursor.connection.cursor() as probe:
                await execute(
                    probe, b"EXPLAIN (ANALYZE, TIMING OFF, FORMAT JSON) " + query, *args, **kwargs
                )
                [[report]] = await probe.fetchall()
                nodes = [report[0]["Plan"]]
                for node in nodes:
                    nodes.extend(node.get("Plans", ()))
                    if node.get("Relation Name") == "reading_minute":
                        work = (node["Actual Rows"] + node.get("Rows Removed by Filter", 0)) * node[
                            "Actual Loops"
                        ]
                        scans.append((node["Node Type"], work, bool(node.get("Index Cond"))))
        return await execute(cursor, query, *args, **kwargs)

    def read_page(after: str | None = None) -> dict:
        scans.clear()
        with monkeypatch.context() as patch:
            patch.setattr(AsyncCursor, "execute", explain)
            reply = night.get("/decoders", after=after) if after else night.get("/decoders")
        print("decoder health scans:", scans)
        assert 0 < sum(rows for _, rows, _ in scans) <= 5000, (
            "Decoder health read beyond one bounded page"
        )
        assert all("Index" in kind for kind, _, _ in scans)
        if after:
            assert all(seek for _, _, seek in scans), (
                "Continuing the archive must seek from its cursor"
            )
        return reply

    page = read_page()
    assert page["partial"] and page["after"]
    [first] = page["decoders"]
    assert (first["recordings"], first["passed"], first["skipped_minutes"], first["found"]) == (
        1,
        4096,
        250,
        [],
    )
    following = read_page(page["after"])
    assert following["partial"] and following["after"] != page["after"]
    [second] = following["decoders"]
    assert (second["recordings"], second["passed"], second["found"]) == (1, 4096, [])

    # Traverse through the middle of recordings to the last page without adding a row twice.
    total = first["passed"] + second["passed"]
    for _ in range(12):
        if not following["after"]:
            break
        following = night.get("/decoders", after=following["after"])
        [last] = following["decoders"]
        assert following["partial"]
        total += last["passed"]
    assert following["after"] is None and total == 40_000 + 25_000
    assert last["recording"] == recent and last["found"] == [[0, 15_000]]
    assert night.get("/decoders", 400, after="not-a-place")["error"]["code"] == "bad_place"


def test_recording_measurements(night: Night) -> None:
    uid = night.record("measurements", 0)
    a, b, width = data.PAGER, data.PAGER + 25_000, 12_500
    pg = night.pg
    pg.execute(
        """INSERT INTO radio.metadata_range (recording_id,freq_hz,width_hz,first,stop)
        SELECT id,%s,%s,rate::bigint*2,rate::bigint*4 FROM radio.recording WHERE uid=%s""",
        (a, width, uid),
    )
    pg.execute(
        """INSERT INTO radio.channel_level
        SELECT id,freq,%s,ARRAY[0,2,6],ARRAY[1,4,8],ARRAY[0.01,0.001,NULL],
            ARRAY[3,5,NULL],ARRAY[6,10,NULL]
        FROM radio.recording,(VALUES (%s),(%s)) AS v(freq) WHERE uid=%s""",
        (width, a, b, uid),
    )
    params = {"first": 3, "stop": 5, "low": a - 2000, "high": a + 2000}
    assert night.get(f"/{uid}/metadata-ranges", **params) == {
        "ranges": [
            {"freq_hz": a, "width_hz": width, "first": 2 * data.RATE, "stop": 4 * data.RATE}
        ],
        "more": False,
    }
    [channel] = night.get(f"/{uid}/channel-levels", **params)["channels"]
    assert (channel["freq_hz"], channel["width_hz"], channel["total"]) == (a, width, 1)
    [point] = channel["points"]
    assert (point["first_s"], point["last_s"], point["mean"], point["peak"]) == (2, 4, 5, 10)
    assert point["noise"] == pytest.approx(0.001)
    assert (
        night.get(f"/{uid}/channel-levels", **(params | {"first": 4, "stop": 6}))["channels"] == []
    )
    for endpoint, key in (("metadata-ranges", "ranges"), ("channel-levels", "channels")):
        assert night.get(f"/{uid}/{endpoint}", 400, first=3)["error"]["code"] == "bad_window"
        assert night.get(f"/{uid}/{endpoint}")[key]
        assert night.get(f"/{'0' * 32}/{endpoint}", 404)["error"]["code"] == "no_recording"

    # Dense recordings remain bounded, but the first and last measurements still appear.
    pg.execute(
        """UPDATE radio.channel_level SET
        first_s=ARRAY(SELECT i FROM generate_series(0,299) i),
        last_s=ARRAY(SELECT i+1 FROM generate_series(0,299) i),
        noise=array_fill(0.01::real,ARRAY[300]),mean=array_fill(3::real,ARRAY[300]),
        peak=array_fill(6::real,ARRAY[300]) WHERE freq_hz=%s""",
        (a,),
    )
    [dense] = night.get(f"/{uid}/channel-levels", first=0, stop=300, low=a - 1, high=a + 1)[
        "channels"
    ]
    assert dense["total"] == 300 and 1 < len(dense["points"]) <= 256
    assert (dense["points"][0]["first_s"], dense["points"][-1]["last_s"]) == (0, 300)


def test_jobs(night: Night) -> None:
    seen, past = EVENING + 5 * MINUTE, datetime.now(UTC) - MINUTE
    night.record("done", 0)
    night.job(2, "ready", seconds=600)
    night.job(3, "running", node="ex-node", attempt=2, heartbeat=seen)
    night.job(4, "running", node="ex-node", attempt=3, heartbeat=seen, expires=past, crashes=1)
    night.job(5, "error", error="MemoryKill", attempt=4, heartbeat=seen)
    night.job(6, loaded=None)
    night.job(7, loaded=None, load_error="OSError")
    reply = night.get("/jobs")
    assert [job["state"] for job in reply["jobs"]] == [
        *("failed", "import_failed", "stalled", "running", "waiting", "queued", "done"),
    ]
    assert reply["counts"] == dict.fromkeys(reply["counts"], 1) and len(reply["counts"]) == 7
    assert (reply["queue"], reply["loading"]) == ("open", True)
    stalled = reply["jobs"][2]
    assert (stalled["attempt"], stalled["crashes"], stalled["seen"]) == (
        3,
        1,
        "2025-10-25T20:05:00.000000Z",
    )
    for job in reply["jobs"]:
        assert "ex-node" not in json.dumps({**job, "technical": None})
    assert reply["jobs"][-1]["recording"] == night.uids["done"]
    assert reply["jobs"][0]["recording"] is None  # it was never imported
    [failed] = night.get("/jobs", state="failed")["jobs"]
    assert failed["technical"]["error"] == "MemoryKill"
    night.pg.execute("INSERT INTO radio.harvest_control VALUES(%s,'','pause')", (PLAN,))
    assert night.get("/jobs")["queue"] == "paused"


def test_jobs_follow_accepted_releases(night: Night) -> None:
    uid = night.record("original", 0)
    pg = night.pg
    pg.execute(move_schema.SCHEMA, prepare=False)
    pg.execute("GRANT SELECT ON radio.harvest_move TO example_read")
    previous = PLAN
    for attempt, release in enumerate(("second", "third", "fourth"), 1):
        plan = digest(release)
        night.job(1, plan=plan, attempt=attempt)
        pg.execute("INSERT INTO radio.harvest_move VALUES(%s,%s,'{}','accepted')", (plan, previous))
        previous = plan
    [job] = night.get("/jobs")["jobs"]
    assert (job["recording"], job["attempt"]) == (uid, 3)
    pg.execute("UPDATE radio.harvest_move SET phase='reverted' WHERE plan=%s", (previous,))
    [job] = night.get("/jobs")["jobs"]
    assert (job["recording"], job["attempt"]) == (uid, 2)


def test_job_pages(night: Night) -> None:
    night.job(1, "ready", heartbeat=EVENING)
    night.job(2, "ready", heartbeat=EVENING)
    night.job(3, "ready")
    night.job(4, "ready")
    night.job(5)
    expected = [row["job"] for row in night.get("/jobs")["jobs"]]
    first = night.get("/jobs", state="queued", limit=1)
    assert first["jobs"][0]["job"] == expected[0]
    night.job(6, "ready", heartbeat=EVENING + MINUTE)  # newer than this open page
    second = night.get("/jobs", state="queued", limit=2, after=first["after"])
    assert [row["job"] for row in second["jobs"]] == expected[1:3]
    third = night.get("/jobs", state="queued", limit=2, after=second["after"])
    assert [row["job"] for row in third["jobs"]] == expected[3:4]
    assert not third["more"] and third["after"] is None
    all_states = night.get("/jobs", limit=5)
    assert night.get("/jobs", after=all_states["after"])["jobs"][0]["job"] == expected[4]
    assert night.get("/jobs", 400, after="garbled")["error"]["code"] == "bad_place"


def test_media(night: Night) -> None:
    share = night.world.folder / "share"

    def stored(name: str, start: float, *names: str, **call: Any) -> None:
        """Load a call for each file, and put the file there unless its name starts with "gone"."""
        folder = Path(PLAN, name, "1", "audio")
        (share / folder).mkdir(parents=True)
        uid = night.record(name, start, calls=tuple(dict(call) for _ in names))
        events = night.pg.execute(
            """SELECT e.id FROM radio.event e JOIN radio.recording r ON r.id=e.recording_id
            WHERE r.uid=%s ORDER BY e.t""",
            (uid,),
        ).fetchall()
        for (event,), file in zip(events, names, strict=True):
            path = f"{STORED}/{folder}/{file}"
            night.pg.execute("UPDATE radio.call SET mp3=%s WHERE event_id=%s", (path, event))
            if not file.startswith("gone"):
                (share / folder / file).write_bytes(b"sound")

    stored("whole", 0, "a.mp3", "b.mp3")
    stored("partly", 20, "a.mp3", "gone.mp3", "link.mp3")
    stored("folder", 40, "a.mp3")
    stored("secret", 60, "gone.mp3", encrypted="yes")
    stored("marked", 70, "gone.mp3", decoded={"protected": True})
    night.record("quiet", 80, texts=1)
    (share / PLAN / "partly/1/audio/link.mp3").unlink()
    (share / PLAN / "partly/1/audio/link.mp3").symlink_to(share / PLAN / "whole/1/audio/a.mp3")
    shutil.rmtree(share / PLAN / "folder")

    def media() -> dict[str, tuple[str, int, int]]:
        reply = night.get("/media", recording=list(night.uids.values()))["media"]
        return {night.names[u]: (m["state"], m["expected"], m["missing"]) for u, m in reply.items()}

    assert media() == {
        "whole": ("available", 2, 0),
        "partly": ("media_missing", 3, 2),
        "folder": ("media_missing", 1, 1),
        "secret": ("none", 0, 0),
        "marked": ("none", 0, 0),
        "quiet": ("none", 0, 0),
    }
    assert night.found(state="media_missing") == ["folder", "partly"]
    first = night.get("", state="media_missing", limit=1)
    assert night.names[first["recordings"][0]["recording"]] == "folder"
    assert night.found(state="media_missing", limit=1, after=first["after"]) == ["partly"]
    assert "media_missing" in first["recordings"][0]["states"]

    # A share that is away says nothing about its files.
    shutil.rmtree(share)
    assert {state for state, *_ in media().values()} == {"storage_missing", "none"}
    away = night.get("", state="media_missing")
    assert (away["recordings"], away["unchecked"]) == ([], 3)


def test_first_heard(night: Night) -> None:
    night.record("old", -100, texts=1)
    night.record("new", 10, texts=2)

    def first() -> dict[str, Any]:
        [one] = night.get("/first-heard", **{"from": at(0), "to": at(60)})["identities"]
        return one

    one = first()
    assert (one["value"], one["name"]) == ("EX-new", None)
    assert one["first"] == "2025-10-25T20:10:01.000000Z"
    # A name shows at once, before any refresh has copied it.
    change(night.client, "name", "EX name", subject=one["id"])
    assert first()["name"] == "EX name"


def test_live_radio_has_its_own_state(night: Night) -> None:
    assert night.get("/live")["live"]["state"] == "not_set"
    with closing(socket.create_server(("127.0.0.1", 0))) as service:
        port = service.getsockname()[1]
        config = night.world.config
        config.write_text(
            config.read_text().replace("[viewer]", f"[viewer]\nlive='http://127.0.0.1:{port}'", 1)
        )
        settings = resolve(load_config(config).viewer, night.world.folder)
        with TestClient(create_app(settings), "http://localhost") as client:
            path = "/api/v1/recordings/live"
            assert client.get(path).json()["live"]["state"] == "available"
            service.close()
            live = client.get(path).json()["live"]
            assert live["state"] == "off" and live["checked"]
            assert client.get("/api/v1/recordings").status_code == 200


def test_a_plain_copy(evening: str, tmp_path: Path) -> None:
    """A copy made by "listen sync" has no queue, no coverage and no tables of the viewer."""
    from tests.viewer.test_app import settings

    with TestClient(create_app(settings(tmp_path, dsn=evening)), "http://localhost") as client:

        def get(path: str, **query: str) -> Any:
            reply = client.get("/api/v1/recordings" + path, params=query)
            assert reply.status_code == 200, reply.text
            return reply.json()

        reply = get("")
        assert len(reply["recordings"]) == len(data.recordings()) and reply["loading"] is False
        assert {tuple(row["states"]) for row in reply["recordings"]} == {("heard",)}
        assert get("", has_spectrum="1")["recordings"] == []
        without = get("", has_spectrum="0", has_clips="0", coverage="1")["recordings"]
        assert [row["recording"] for row in without] == [
            row["recording"] for row in reply["recordings"]
        ]
        assert all(row["coverage"] is None for row in without)
        jobs = get("/jobs")
        assert (jobs["queue"], jobs["jobs"]) == ("none", [])
        hour = get("/timeline", **{"from": "2025-10-26T01:30Z", "to": "2025-10-26T03:00Z"})
        [first] = [row for row in hour["receivers"] if row["receiver"] == ONE]
        assert [gap["state"] for gap in first["gaps"]] == ["unknown"]
        assert first["gaps"][0]["end"] == "2025-10-26T03:00:00.000000Z"
        one = get("/" + reply["recordings"][0]["recording"])
        assert one["decoders"] and all(d["searched"] is None for d in one["decoders"])
        assert (one["job"], one["runs"]) == (None, [])
        assert one["coverage"] is None and all(d["passed"] is None for d in one["decoders"])
        assert get("/decoders")["decoders"] == []
        assert get(f"/{one['recording']}/metadata-ranges") == {"ranges": [], "more": False}
        assert get(f"/{one['recording']}/channel-levels") == {"channels": [], "more": False}
        assert get("/first-heard", **{"from": "2025-10-25T22:00Z", "to": "2025-10-26T04:00Z"})[
            "identities"
        ]
