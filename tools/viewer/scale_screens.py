"""Invented traffic and real first-page reads for the screen mode of viewer-scale."""

from __future__ import annotations

import time
from typing import TYPE_CHECKING, Any

import psycopg

from airsweeper.viewer.api import PREFIX, discover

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


def read(viewer: TestClient, name: str, uid: str, frames: int) -> float:
    """Time the whole GET, not the proof that the response contained useful data."""
    path, field = PAGES[name]
    url = PREFIX + path.format(uid=uid)
    start = time.perf_counter()
    reply = viewer.get(url)
    elapsed = (time.perf_counter() - start) * 1000
    if reply.status_code == 504:
        return float("inf")
    reply.raise_for_status()
    result: dict[str, Any] = reply.json()
    assert result[field], f"{name}: empty {field}"
    if name in ("overview", "frames", "timeline"):
        # Some versions count the whole history. A bounded page must say that more follows.
        if result["count_state"] == "exact":
            if name != "timeline":
                assert result["frames" if name == "overview" else "events"] == frames
        else:
            assert result["count_state"] == "at least" and result["after"]
            assert 0 < result["events"] < frames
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
