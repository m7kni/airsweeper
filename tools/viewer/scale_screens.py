"""Invented traffic and real first-page reads for the screen mode of viewer-scale."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Generator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from threading import Condition, Event
from typing import TYPE_CHECKING, Any
from urllib.parse import urlencode

import psycopg

from airsweeper import listen_search, listen_store
from airsweeper.viewer import refresh
from airsweeper.viewer.api import PREFIX, discover
from airsweeper.viewer.db import READ_SECONDS, Database
from tests.viewer import data
from tests.viewer.data import servers

if TYPE_CHECKING:
    from starlette.testclient import TestClient

# IDs 9 to 13 follow the eight example types. Keep the skew in the existing group list.
LISTS = """
INSERT INTO protocol(name,family) VALUES ('dmr','voice'),('telemetry-crc8','srd'),
  ('aprs','packet'),('lrpt','satellite'),('pocsag','pager');
INSERT INTO decoder(name,version) VALUES ('packet-lrpt','1');
UPDATE party SET scheme=replace(scheme,'example-','dmr-');
INSERT INTO party(scheme,value) SELECT 'sensor','EX-S'||i FROM generate_series(1,200) i;
INSERT INTO party(scheme,value) SELECT 'aprs','EX-A'||i FROM generate_series(1,200) i;
"""

# The picture worker checks the frame and filename before indexing the gallery. No image I/O.
PICTURE = """jsonb_build_object('check','CCSDS Reed-Solomon (255,223)',
    'decoded',jsonb_build_object('type','lrpt','variant','meteor_m2-x_lrpt','image',key||'.png',
      'width',128,'height',128,'frames_in_run',8))"""

DETAIL = """
INSERT INTO event_party SELECT i,p.id,'device',t FROM part
  JOIN party p ON p.scheme='sensor' AND p.value='EX-S'||(1+b%%200) WHERE protocol=10;
INSERT INTO measurement(event_id,party_id,t,name,value,unit)
  SELECT i,p.id,t,'temperature',c%%300/10.0,'C' FROM part
  JOIN party p ON p.scheme='sensor' AND p.value='EX-S'||(1+b%%200) WHERE protocol=10;
INSERT INTO event_party SELECT i,p.id,'sender',t FROM part
  JOIN party p ON p.scheme='aprs' AND p.value='EX-A'||who WHERE protocol=11;
-- Keep the packets, but only some carry a fix. At one APRS packet per hundred events,
-- sampling a fraction 300000/rows gives about 3000 fixes, or all on small runs.
-- Leave the final day empty so a newest-first lookup must reach into older history.
INSERT INTO position(event_id,party_id,t,geog,format)
  SELECT i,p.id,t,ST_SetSRID(ST_MakePoint(b/1e6,c/1e6),4326)::geography,'aprs'
  FROM part JOIN party p ON p.scheme='aprs' AND p.value='EX-A'||who WHERE protocol=11
    AND t < (SELECT max(start+seconds*interval '1 second') FROM recording) - interval '1 day'
    AND abs(hashint8extended(i,4)%%1000000) < 1e6*300000/%(rows)s;
"""

# Each hand edit in this fresh fixture represents one change, in item order.
HISTORY = """
INSERT INTO viewer.change_set(source,edit)
  SELECT source,jsonb_build_object('kind',kind,'subject',subject,'value',value)
  FROM viewer.edit ORDER BY item;
INSERT INTO viewer.change(change_set,kind,subject,source,item,after,result)
  SELECT item,kind,subject,source,item,value,'done' FROM viewer.edit;
"""


def verify(pg: psycopg.Connection, rows: int) -> int:
    """Check the independent source counts, even if a slow screen never returns."""
    [(frames, devices, points, pictures, messages, gap)] = pg.execute("""
        SELECT count(*) FILTER (WHERE p.name='dmr' AND kind='frame'),
          (SELECT count(*) FROM measurement),(SELECT count(*) FROM position),
          count(*) FILTER (WHERE p.name='lrpt' AND checked='passed'),(SELECT count(*) FROM document),
          extract(epoch FROM max(e.t)-(SELECT max(t) FROM position))/3600
        FROM event e JOIN protocol p ON p.id=e.protocol_id""").fetchall()
    assert 0.78 < frames / rows < 0.82 and min(devices, pictures, messages) > 0
    expected = min(rows / 100, 3000)
    assert 0.7 * expected < points < 1.3 * expected and gap >= 23
    print(
        f"{frames:,} trunked frames ({frames / rows:.1%}), {devices:,} readings, "
        f"{points:,} positions (last {gap:.1f} h before end), {pictures:,} picture frames, "
        f"{messages:,} messages",
        flush=True,
    )
    return frames


PAGES = {
    **{
        view: (f"/trunked/summary?view={view}", "rows")
        for view in ("channels", "groups", "handsets", "pairs")
    },
    "overview": ("/trunked/summary?view=overview", "frames"),
    "frames": ("/trunked/summary?view=frames", "breakdown"),
    "timeline": ("/trunked/summary?view=timeline", "breakdown"),
    "frame-list": ("/trunked/items?view=frames", "items"),
    "timeline-list": ("/trunked/items?view=timeline", "items"),
    "map": ("/positions", "points"),
    "coverage": ("/coverage", "rows"),
    "pictures": ("/pictures", "items"),
    "messages": ("/messages", "items"),
    "devices": ("/devices", "devices"),
    "packets": ("/packets", "items"),
    "edits": ("/changes", "changes"),
    "waterfall": (
        "/recordings/{uid}/overlay?first=0&stop=3600&low=398800000&high=401200000&mode=density",
        "cells",
    ),
}


def missing(chosen: list[str]) -> list[str]:
    """Catch unavailable screens before building a full database."""
    from starlette.routing import Route

    paths = {route.path for route in discover() if isinstance(route, Route)}
    return [name for name in chosen if PAGES[name][0].partition("?")[0] not in paths]


def client(dsn: str) -> TestClient:
    """In-process, read-only viewer with no file roots or live service."""
    from starlette.testclient import TestClient

    from airsweeper.viewer.app import create_app
    from airsweeper.viewer.settings import Settings

    settings = Settings("", 0, ("localhost",), dsn, "", {}, None, (), "")
    return TestClient(create_app(settings), "http://localhost")


Span = tuple[float, float]
_MESSAGES = 1024


def check_summaries(pg: psycopg.Connection) -> None:
    """A refresh can finish with a deferred step. The next batch could clear its failure."""
    failed = pg.execute(
        "SELECT step FROM viewer_derived.loaded WHERE failed IS NOT NULL LIMIT 1"
    ).fetchone()
    assert not failed, f"screen summaries failed: {failed[0]}"


class Load:
    """Alternate two sealed versions so every sync replaces a real batch, never a no-op."""

    def __init__(self, folder: Path) -> None:
        self._changed = Condition()
        self._active = ""
        self.versions = []
        self.number = 0
        for version in range(2):
            made = data.Recording("scale", "EX-Load", datetime(2025, 1, 15, tzinfo=UTC), data.PAGER)
            for i in range(_MESSAGES):
                made.heard("pocsag", i * 3, decoded={"text": f"Test batch {version} message {i}"})
            path = folder / f"batch-{version}.db"
            with listen_store.run(path, {}) as (store, run):
                listen_store.insert(store, run, data.AUDIO, made.rows, made.source)
            self.versions.append((path, sha256(path.read_bytes()).hexdigest()))
            self.owner = made.source["uid"]

    def _signal(self, phase: str) -> None:
        with self._changed:
            self._active = phase
            self._changed.notify_all()

    @contextmanager
    def _phase(
        self, phase: str, spans: list[Span], started: Event | None = None
    ) -> Generator[None]:
        """Signal the reader, but measure only the work, not the notification."""
        self._signal(phase)
        if started is not None:
            started.set()
        begin = time.perf_counter()
        try:
            yield
        finally:
            spans.append((begin, time.perf_counter()))
            self._signal("")

    def wait_for_warm(self, index: int, repeat: int, deadline: float) -> None:
        """Start the two halves in different phases. Between them either phase suffices."""
        # With just one warm request the cold GET covers import, the warm one refresh.
        if index == repeat // 2:
            wanted = ("refresh",)
        elif index == 0:
            wanted = ("import",)
        else:
            wanted = ("import", "refresh")
        with self._changed:
            ready = self._changed.wait_for(
                lambda: self._active == "done" or self._active in wanted,
                timeout=deadline - time.monotonic(),
            )
            if not ready or time.monotonic() >= deadline:
                raise TimeoutError("warm budget exhausted waiting for load phase")
            if self._active == "done":
                raise RuntimeError("load ended before warm GET")

    def _import(self, pg: psycopg.Connection, loads: list[Span], started: Event) -> None:
        path, digest = self.versions[self.number % 2]
        with self._phase("import", loads, started):
            _, written, _ = listen_search.sync(
                pg, path, owner=self.owner, part="events", digest=digest
            )
        assert written == _MESSAGES, f"import wrote {written} messages"
        self.number += 1

    @contextmanager
    def importing(self, dsn: str) -> Generator[list[Span]]:
        """For the Frames walk, keep replacing batches without waiting for derived tables."""
        started, stop = Event(), Event()
        loads: list[Span] = []
        gets: list[Span] = []

        def write() -> None:
            with servers.connect(dsn) as pg:
                pg.execute("SET search_path=radio,public")
                while not stop.is_set():
                    self._import(pg, loads, started)

        with ThreadPoolExecutor(1) as pool:
            worker = pool.submit(write)
            worker.add_done_callback(lambda _: started.set())
            try:
                if not started.wait(60):
                    raise TimeoutError("import did not start")
                if worker.done():
                    worker.result()
                yield gets
            finally:
                stop.set()
                worker.result()
        # Both lists are in time order. Check actual overlap, not just a running thread.
        index = 0
        for page, (start, end) in enumerate(gets, 1):
            while index < len(loads) and loads[index][1] <= start:
                index += 1
            assert index < len(loads) and loads[index][0] < end, f"no import on page {page}"
        print(
            f"{len(loads)} imports of {_MESSAGES} messages overlapped {len(gets)} GETs", flush=True
        )

    async def _work(self, dsn: str, started: Event, stop: Event) -> tuple[list[Span], list[Span]]:
        loads, updates = [], []
        db = Database(dsn, dsn)
        await db.open()
        try:
            with servers.connect(dsn) as pg:
                pg.execute("SET search_path=radio,public")
                while not stop.is_set():
                    self._import(pg, loads, started)
                    with self._phase("refresh", updates):
                        caught_up = await refresh.refresh(db, 3600)
                    assert caught_up, "refresh did not finish"
                    check_summaries(pg)
                # The latest import has new event IDs. Stale search rows cannot match them.
                [(indexed,)] = pg.execute(
                    """SELECT count(*) FROM harvest_source h
                    JOIN recording r ON r.id=h.recording_id JOIN event e ON e.recording_id=r.id
                    JOIN viewer_derived.search_item s ON s.recording=r.uid AND s.event=e.id
                    WHERE h.source=%s""",
                    (self.owner,),
                ).fetchall()
                assert indexed == _MESSAGES, f"refresh indexed {indexed} messages"
        finally:
            await db.close()
        return loads, updates

    @contextmanager
    def during(self, dsn: str, name: str) -> Generator[list[Span]]:
        """Bracket only the GETs, never cache eviction. Join and surface worker failures."""
        self.cold_requests = 1
        started, stop = Event(), Event()
        gets: list[Span] = []
        with ThreadPoolExecutor(1) as pool:
            worker = pool.submit(asyncio.run, self._work(dsn, started, stop))
            worker.add_done_callback(lambda _: self._signal("done"))
            worker.add_done_callback(lambda _: started.set())
            try:
                if not started.wait(60):
                    raise TimeoutError("load did not start")
                if worker.done():
                    worker.result()
                yield gets
            finally:
                stop.set()
                loads, updates = worker.result()

        def overlaps(spans: list[Span]) -> set[int]:
            return {i for i, (a, b) in enumerate(gets) if any(a < y and b > x for x, y in spans)}

        importing, refreshing = overlaps(loads), overlaps(updates)
        cold = set(range(self.cold_requests))
        warm_imports, warm_refreshes = importing - cold, refreshing - cold
        print(
            f"  {name}: imports={len(loads)} x {_MESSAGES} messages, refreshes={len(updates)}; "
            f"GETs overlapping import {len(importing)}, refresh {len(refreshing)}, "
            f"either {len(importing | refreshing)}/{len(gets)}; "
            f"warm import {len(warm_imports)}, warm refresh {len(warm_refreshes)}",
            flush=True,
        )
        assert (
            0 in importing
            and warm_refreshes
            and (warm_imports or len(gets) == self.cold_requests + 1)
            and len(importing | refreshing) == len(gets)
        ), f"{name}: missing load overlap"


def frame_night(dsn: str, load: Load, night: int) -> None:
    """Check the desktop's default pages against source keys, including both ends of the night."""
    start, end = datetime(2025, 1, 1, tzinfo=UTC), datetime(2025, 1, 1, 8, tzinfo=UTC)
    with servers.connect(dsn) as pg:
        expected = pg.execute(
            """SELECT e.event_key, r.uid FROM radio.event e
            JOIN radio.recording r ON r.id=e.recording_id JOIN radio.protocol p ON p.id=e.protocol_id
            WHERE e.kind='frame' AND p.name='dmr' AND e.t>=%s AND e.t<%s
            ORDER BY e.t DESC,e.uid DESC,r.uid DESC""",
            (start, end),
        ).fetchall()
    assert 0.78 < len(expected) / night < 0.82
    for phase in ("during imports", "at rest"):
        busy = phase == "during imports"
        print(f"Frames {phase}: {len(expected):,} expected", flush=True)
        params = {"from": start.isoformat(), "to": end.isoformat()}
        offset = 0
        times = []
        marker = None
        with client(dsn) as viewer, load.importing(dsn) if busy else nullcontext() as gets:
            while True:
                before = time.perf_counter()
                reply = viewer.get(
                    PREFIX + PAGES["frame-list"][0], params={"view": "frames", **params}
                )
                after = time.perf_counter()
                if gets is not None:
                    gets.append((before, after))
                times.append(after - before)
                assert reply.status_code == 200, (len(times), reply.status_code, reply.text[:200])
                assert times[-1] < 1, f"Frames page {len(times)} took {times[-1]:.3f} s"
                page = reply.json()
                marker = marker or page["marker"]
                assert marker and page["marker"] == marker
                rows = [(item["key"], item["recording"]) for item in page["items"]]
                wanted = expected[offset : offset + len(rows)]
                assert rows and rows == [(key, uid.hex) for key, uid in wanted], (
                    f"stalled or wrong row at {offset}"
                )
                offset += len(rows)
                if page["after"] is None:
                    break
                assert page["after"] and page["after"] != params.get("after")
                params["after"] = page["after"]
        assert offset == len(expected), f"stopped at {offset} of {len(expected)}"
        print(
            f"Frames {phase}: {offset:,} rows, {len(times):,} pages, slowest {max(times) * 1000:.1f} ms",
            flush=True,
        )


def read(
    viewer: TestClient, name: str, uid: str, frames: int, gets: list[Span] | None = None
) -> float:
    """Time the first useful rows, including any requests to continue the same walk."""
    path, field = PAGES[name]
    url = PREFIX + path.format(uid=uid)
    target = url
    marker = None
    seen: set[str] = set()
    first = start = time.perf_counter()
    while True:
        reply = viewer.get(target)
        finish = time.perf_counter()
        if gets is not None:
            gets.append((start, finish))
        elapsed = (finish - first) * 1000
        if reply.status_code == 504 or elapsed > READ_SECONDS * 1000:
            print(f"{name}: timeout after {len(seen) + 1} GETs, {elapsed:.1f} ms", flush=True)
            return float("inf")
        reply.raise_for_status()
        result: dict[str, Any] = reply.json()
        if marker:
            assert result.get("marker") == marker, f"{name}: changed marker"
        if result[field]:
            break
        trunked = name in ("frame-list", "timeline-list")
        if not trunked and (name not in ("map", "messages") or result.get("complete") is not False):
            break
        after = result.get("after")
        marker = result.get("marker")
        assert after and marker and result.get("searched_back_to"), f"{name}: empty without cursor"
        assert after not in seen, f"{name}: repeated cursor"
        seen.add(after)
        # Search cursors carry the marker themselves. Only the two trunked
        # routes accept it as a separate parameter.
        if trunked:
            target = url + "&" + urlencode({"after": after, "marker": marker})
        else:
            target = url + "?" + urlencode({"after": after})
        start = time.perf_counter()
    assert result[field], f"{name}: empty {field}"
    if seen:
        print(f"{name}: {len(seen) + 1} GETs, {elapsed:.1f} ms to first rows", flush=True)
    if name in ("overview", "frames", "timeline"):
        if result["after"] is not None:
            assert result["count_state"] == "at least" and result["after"]
            assert "pending" not in result and 0 < result["events"] < frames
        else:
            # Load replaces one pager recording. An hourly count can omit it while
            # refresh catches up, but that cannot cost us any trunked frames.
            pending = result.get("pending", 0)
            assert type(pending) is int and pending in (0, 1)
            assert not pending or gets is not None
            assert result["count_state"] == ("at least" if pending else "exact")
            if name == "overview":
                assert result["frames"] == frames < result["events"]
            elif name == "frames":
                assert result["events"] == frames
            else:
                # The mixed fixture has control frames and DMR calls on the timeline.
                activity = {row["label"]: row["events"] for row in result[field]}
                assert len(result[field]) == 2 and activity.keys() == {"control", "call"}
                assert activity["control"] == frames and activity["call"] > 0
        if name == "overview":
            assert all(result[key]["rows"] for key in ("channels", "groups", "handsets"))
        else:
            assert sum(row["events"] for row in result[field]) == result["events"]
    elif name == "coverage":
        assert result["enabled"] is False and any(row["ready"] for row in result[field])
    elif name == "devices":
        assert any(row["readings"] for row in result[field])
    elif name == "messages":
        assert any(row.get("text") for row in result[field])
    elif name == "edits":
        assert all(row["counts"]["done"] for row in result[field])
    return elapsed
