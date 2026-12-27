"""Field links, searches and counts for the same invented calls."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from tests.viewer.data import servers
from tests.viewer.test_edits import change
from tests.viewer.test_refresh import catch_up, load
from tests.viewer.test_search import everything, extra, made_world, total


def test_shared_field_policy(tmp_path: Path) -> None:
    if os.getenv("TEST_PARADEDB") != "1":
        pytest.skip("set TEST_PARADEDB=1 with Docker and the search extra")
    with servers.paradedb() as (_, dsn), servers.connect(dsn) as pg:
        world = made_world(tmp_path, pg, dsn)
        load(world, extra())
        pg.execute("""UPDATE radio.event SET fields=fields ||
            '{"decoded":{"status":"silver","system":{"opcode":["violet"],"reading":["amber"]}}}'::jsonb
            WHERE kind='call'""")
        first, second = [
            key
            for (key,) in pg.execute(
                "SELECT event_key FROM radio.event WHERE kind='call' ORDER BY t DESC"
            )
        ]
        client = world.browser()
        try:
            for key in (first, second):
                change(client, "correction", "ochre", key, subject="decoded.system.reading")
                change(client, "correction", "indigo", key, subject="field.system.opcode")
                change(
                    client,
                    "correction",
                    [{"opcode": "mint", "reading": "peach"}],
                    key,
                    subject="system",
                )
            catch_up(world)

            def check(q: str, *expected: str) -> None:
                assert [row["key"] for row in everything(client, q=q)] == list(expected), q
                assert total(client, q=q)["count"] == len(expected), q

            for mark in (
                "encrypted=true",
                "fields=fields || '{\"protected\":true}'",
                "fields=jsonb_set(fields,'{decoded,protected}','true')",
                None,
            ):
                pg.execute(
                    "UPDATE radio.event SET encrypted=false, fields=(fields-'protected') #- '{decoded,protected}' WHERE event_key=%s",
                    (second,),
                )
                if mark:
                    pg.execute(f"UPDATE radio.event SET {mark} WHERE event_key=%s", (second,))
                else:
                    pg.execute(
                        "UPDATE radio.call SET status='encrypted' WHERE event_id=(SELECT id FROM radio.event WHERE event_key=%s)",
                        (second,),
                    )
                item = client.get(f"/api/v1/items/{second}").json()
                assert item["encrypted"]
                system = next(part for part in item["fields"] if part["name"] == "system")
                parts = {part["name"]: part for part in system["parts"]}
                assert "hidden" in parts["reading"]
                check(parts["opcode"]["parts"][0]["find"], first, second)
                check("field.system.reading:amber", first)
                check("field.system.reading:ochre", first)
                check("field.system.opcode:indigo", first, second)
                check("correction:mint", first, second)
                check("correction:peach", first)
                check("ochre", first)
                check("field.status:silver", first)
                if mark is None:
                    check("field.status:ok", first)
                    check("field.status:encrypted", second)
        finally:
            client.__exit__(None, None, None)
