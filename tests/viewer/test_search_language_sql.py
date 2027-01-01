"""Compile and walk extended filters on a disposable search copy, with invented rows only."""

from __future__ import annotations

import os
from datetime import UTC, datetime
from pathlib import Path

import pytest
from psycopg import AsyncConnection

from airsweeper.packs import Band, BandPlan
from airsweeper.viewer import paging
from airsweeper.viewer.query import Filter, language, match, parse, search, walk
from tests.viewer import data
from tests.viewer.data import servers
from tests.viewer.test_edits import change
from tests.viewer.test_refresh import catch_up, load
from tests.viewer.test_search import made_world


def test_walks_the_whole_boolean_filter(tmp_path: Path) -> None:
    if os.getenv("TEST_PARADEDB") != "1":
        pytest.skip("set TEST_PARADEDB=1 with Docker and the search extra")
    now = datetime(2025, 3, 30, 12, tzinfo=UTC)
    centre = 100_000_000
    plan = BandPlan("example", (Band(centre, centre + 12_500, "EX-Band"),))
    with servers.paradedb() as (_, dsn), servers.connect(dsn) as pg:
        tmp_path.chmod(0o700)
        world = made_world(tmp_path, pg, dsn)
        rec = data.Recording("language", "EX-Receiver", datetime(2025, 3, 30, tzinfo=UTC), centre)
        for second, value in ((1, "27"), (2, 10), (3, True), (4, 25), (5, 19)):
            rec.heard("example", second, decoded={"text": "plain", "temperature": value})
        rec.heard(
            "example",
            6,
            decoded={"text": "mint"},
            parties=[{"scheme": "sensor", "value": "EX-6", "role": "source"}],
        )
        rec.heard("example", 7, decoded={"text": "mint"}, channel=1)
        rec.heard("other", 8, decoded={"text": "mint"})
        rec.heard("example", 9, decoded={"text": "plain", "temperature": 88, "protected": True})
        rec.heard("example", 10, decoded={"text": "plain", "temperature": [2, 22]})
        rec.heard("example", 11, decoded={"text": "plain", "temperature": "not a number"})
        rec.add(
            "calls",
            "dmr",
            12,
            slot=1,
            code="CC 7",
            source="EX-12",
            seconds=3,
            status="ok",
            talkgroup="EX-TG7",
            group=True,
            file="ex-12.mp3",
        )
        load(world, rec)
        keys = {
            t.second: (key, uid.hex)
            for t, key, uid in pg.execute("""SELECT e.t,e.event_key,r.uid FROM radio.event e
                JOIN radio.recording r ON r.id=e.recording_id""")
        }
        client = world.browser()
        try:
            change(client, "tag", True, keys[4][0], tag="seen")
            change(client, "correction", "35", keys[5][0], subject="temperature")
            change(client, "name", "EX-Named", subject="sensor::EX-6")
            pg.execute(
                """WITH picked AS (
                  SELECT e.sample_start AS sample,r.uid,r.start FROM radio.event e
                  JOIN radio.recording r ON r.id=e.recording_id WHERE e.event_key=%s
                ), made AS (
                  INSERT INTO viewer_derived.clip_set(plan,ordinal,recording,published,attempt,start,rate_hz,longest,state)
                  SELECT 'example',0,uid,true,1,start,1000000,1,'available' FROM picked RETURNING id
                )
                INSERT INTO viewer_derived.clip(set_id,key,first,samples,centre_hz,width_hz,rate_hz,
                   stored,scale,start,bytes,sha256,meta_sha256,state,seen)
                SELECT id,'example',sample,1,%s,1000,1000000,1,1,start,1,'example','example','available',1
                FROM made CROSS JOIN picked""",
                (keys[6][0], centre),
            )
            response = client.post(
                "/api/v1/collections",
                json={
                    "name": "EX-Evidence",
                    "items": [
                        {
                            "key": keys[6][0],
                            "recording": keys[6][1],
                            "evidence": "",
                            "verified": None,
                        }
                    ],
                },
            )
            assert response.status_code == 200, response.text
            catch_up(world)

            async def listed(conn: AsyncConnection, given: Filter) -> list[int]:
                compiled = await language.compile(
                    conn, given, await paging.last_id(conn), now=now, base=match.compile
                )
                found = await walk.walk(conn, compiled, None, 20, walk.Clock(2))
                assert found.place is None
                rows = await search._items(conn, compiled, [one.event for one in found.rows])
                return [datetime.fromisoformat(row["t"]).second for row in rows]

            cases = {
                "on:today kind:message band:EX-Band type:example (-has:tag field.temperature>=20 OR text:mint)": [
                    10,
                    6,
                    5,
                    1,
                ],
                "kind:message (type:other OR type:example) (type:other OR check:failed)": [8],
                'kind:message -kind:call -frame:registration -id:EX-Missing collection:"EX-Evidence"': [
                    6
                ],
                "kind:message field.temperature>=20 -check:passed": [],
                "kind:message field.temperature>=20": [10, 5, 4, 1],
                "kind:message field.temperature<20 -field.temperature>=20": [2],
                "kind:message has:name has:clip": [6],
                "kind:message has:name -id:EX-6": [],
                "kind:message has:clip -has:name": [],
                "kind:call transcript_state:waiting": [12],
            }
            for text, expected in cases.items():
                given, _ = parse(text, reference_plan=plan)
                stored = Filter.read(given.json())
                assert world.run(lambda conn, stored=stored: listed(conn, stored)) == expected, text
        finally:
            client.__exit__(None, None, None)
