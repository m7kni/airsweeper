"""Handset texts with missing parts, through the real command and database."""

import json
import os
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import urlopen

import pytest

from airsweeper import listen_search
from airsweeper.viewer import migrate
from tests.viewer.data import messages, servers


def test_handset_texts_keep_header_state_without_inventing_text(tmp_path: Path) -> None:
    if os.getenv("TEST_PARADEDB") != "1":
        pytest.skip("set TEST_PARADEDB=1 with Docker and the search extra")
    with servers.paradedb() as (_, dsn), servers.connect(dsn) as pg:
        listen_search.initialise(pg)
        recording, keys = messages.load(pg, tmp_path)
        reader = servers.reader(pg, dsn)
        with pg.transaction():
            for group in migrate.SCHEMAS:
                migrate.apply(pg, group)
            migrate._let_read(pg, servers.READER)
        with servers.viewer(tmp_path, reader) as url:

            def get(path, **params):
                with urlopen(f"{url}api/v1/{path}?{urlencode(params)}", timeout=5) as response:
                    return json.load(response)

            asked = {"recordings": [recording], "types": ["dmr-data"]}
            reply = get("messages", filter=json.dumps(asked), limit=1)
            [incomplete] = reply["items"]
            assert incomplete["key"] == keys[10] and incomplete["recording"] == recording
            assert incomplete["checked"] == "passed" and incomplete["payload_state"] == "incomplete"
            assert incomplete["text"] is None and incomplete["text_state"] == "absent"
            assert [(p["role"], p["id"]) for p in incomplete["identities"]] == [
                ("receiver", "dmr-radio::EX-M05"), ("sender", "dmr-radio::EX-M04"),
            ]  # fmt: skip
            asked = json.dumps(reply["filter"])
            [complete] = get("messages", filter=asked, after=reply["after"])["items"]
            assert complete["key"] == keys[9] and complete["recording"] == recording
            assert complete["payload_state"] == "complete" and complete["text"] == "Windmill ready"
            assert get("search/count", filter=asked, marker=reply["marker"])["count"] == 2
            assert [r["key"] for r in get("search", filter=asked)["items"]] == [keys[10], keys[9]]

            # Even if a stored document names its own recording, neither reader may return it.
            pg.execute(
                """UPDATE radio.document d SET text=r.path FROM radio.event e
                JOIN radio.recording r ON r.id=e.recording_id
                WHERE d.event_id=e.id AND e.event_key=%s""",
                (keys[9],),
            )
            [_, hidden] = get("messages", filter=asked)["items"]
            assert hidden["text_state"] == "hidden" and hidden["text"] is None
            [part] = get(f"items/{keys[9]}", recording=recording)["texts"]
            assert part["hidden"] and part["text"] is None
