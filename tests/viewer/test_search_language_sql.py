"""Execute extended filters through the real HTTP service and disposable search copy."""

from __future__ import annotations

import os
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

import pytest

from airsweeper.packs import Band, BandPlan
from airsweeper.viewer.query import search
from airsweeper.viewer.refresh import rules as rule_worker
from tests.viewer import data
from tests.viewer.data import servers
from tests.viewer.test_edits import change
from tests.viewer.test_refresh import catch_up, load
from tests.viewer.test_rules import save
from tests.viewer.test_search import made_world
from tests.viewer.test_search_language_http import get, post


def test_walks_the_whole_boolean_filter(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    if os.getenv("TEST_PARADEDB") != "1":
        pytest.skip("set TEST_PARADEDB=1 with Docker and the search extra")
    now = datetime(2025, 3, 30, 12, tzinfo=UTC)
    monkeypatch.setattr(search, "_reference_time", lambda: now)
    centre = 100_000_000
    plan = BandPlan("example", (Band(centre, centre + 12_500, "EX-Band"),))
    with servers.paradedb() as (_, dsn), servers.connect(dsn) as pg:
        tmp_path.chmod(0o700)
        world = made_world(tmp_path, pg, dsn)
        world.settings = replace(world.settings, reference_plan=plan)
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
        rec.heard("lte", 13, decoded={"cell_id": 17, "type": "state"})
        rec.heard("lte", 14, decoded={"cell_id": 23, "type": "state"})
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

            [band] = get(client, "bands", low=centre, high=centre + 1)["bands"]
            assert band["name"] == "EX-Band"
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
                "from:-24h kind:message (text:mint OR field.temperature>=25) -check:failed": [
                    8,
                    7,
                    6,
                    5,
                    4,
                    1,
                ],
                "last:7d kind:frame (cell_id:17 OR field.cell_id>20) -check:failed": [14, 13],
                "(kind:frame OR kind:message) (cell_id:17 OR has:clip)": [13, 6],
            }
            for text, expected in cases.items():
                reply = get(client, "search", q=text)
                assert reply["complete"]
                found = [datetime.fromisoformat(row["t"]).second for row in reply["items"]]
                assert found == expected, text
                if reply["filter"].keys() & {"all_of", "any_of"}:
                    reopened = get(client, "search", filter=reply["filter"])
                    assert [row["key"] for row in reopened["items"]] == [
                        row["key"] for row in reply["items"]
                    ]

            question = "on:today (transcript_state:waiting OR tag:allow)"
            cards = get(client, "calls/conversations", q=question)
            assert [card["key"] for card in cards["items"]] == [keys[12][0]]
            params = {"filter": cards["filter"], "marker": cards["marker"]}
            assert get(client, "calls/conversations/count", **params)["count"] == 1
            assert post(client, "calls/conversations/freeze", params)["items"] == 1

            # The worker evaluates a rule against trial item edits. A collection is a global
            # definition and must still supply the same match as the preview and save.
            save(
                client,
                {
                    "name": "EX evidence rule",
                    "tag": "EX Listed",
                    "enabled": True,
                    "search": {"q": 'collection:"EX-Evidence" OR check:failed'},
                },
            )
            world.run(lambda conn: rule_worker.apply(conn, UUID(hex=keys[6][1])))
            tagged = get(client, "search", q='tag:"EX Listed"')
            assert [row["key"] for row in tagged["items"]] == [keys[6][0]]
        finally:
            client.__exit__(None, None, None)
