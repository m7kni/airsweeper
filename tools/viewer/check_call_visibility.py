"""Compare the feed and Calls on invented metadata. No media root or audio is needed."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory

from playwright.sync_api import Page, expect

from airsweeper import listen_feed, listen_store
from tests.test_web_conversations import _client
from tests.viewer import data
from tools.viewer.check_calls import load
from tools.viewer.check_player import until
from tools.viewer.check_search import prepare, settled, shown, visit
from tools.viewer.run import Viewer

HZ = 452_000_000


def scene() -> data.Recording:
    made = data.Recording("visibility", "EX-Example", data.CLOCK_CHANGE, HZ)
    for n, seconds in enumerate([0.699, 0.7, 2, 2, 0.1, 0.25, 0.25, 0.25, 0.25]):
        made.add(
            "calls",
            "dmr",
            n * 30,
            seconds=seconds,
            slot=1,
            status="encrypted-skip" if n == 4 else "audio",
            encrypted=n == 4,
            audio_peak_dbfs={2: -51, 3: -50}.get(n),
            level_db=-80,
        )
    for n in (5, 6, 7, 8):
        made.heard(
            "dmr",
            n * 30 + (0.26 if n == 7 else 0.25),
            passed=n != 6,
            decoded={"slot": 2 if n == 8 else 1, "text": "Example"},
        )
    return made


def legacy(made: data.Recording) -> tuple[list[int], list[int]]:
    with TemporaryDirectory() as folder:
        source, feed = Path(folder) / "source.db", Path(folder) / "feed.db"
        with listen_store.run(source, {}) as (db, run):
            listen_store.insert(db, run, data.AUDIO, made.rows, made.source)
        listen_feed.publish(source, feed, Path(folder))
        # Supply the feed's measured silence bit directly instead of decoding a file.
        with closing(sqlite3.connect(feed)) as db:
            db.execute("UPDATE calls SET hidden=1 WHERE fields->>'audio_peak_dbfs' < -50")
            db.commit()
        with _client(Path(folder), conversation_database=feed.name) as client:

            def read(all_calls: int) -> list[int]:
                reply = client.get("/api/conversations", params={"all": all_calls})
                assert reply.status_code == 200
                return [
                    int((datetime.fromisoformat(part["utc"]) - made.start).total_seconds()) // 30
                    for item in reply.json()["items"]
                    for part in item["parts"]
                ]

            return read(0), read(1)


def compare(page: Page, viewer: Viewer, *, keyboard: bool) -> None:
    made = scene()
    old, every = legacy(made)
    assert old == [3, 1] and every == list(reversed(range(9))), (old, every)
    # Unlike the feed, the viewer keeps encryption and checked overlap visible.
    visible = [5, 4, *old]
    load(viewer, made)
    prepare(viewer)
    keys = [
        row[0]
        for row in viewer.pg.execute(
            "SELECT event_key FROM event WHERE freq_hz=%s AND kind='call' ORDER BY t", (HZ,)
        )
    ]
    assert len(keys) == len(every)
    tab = "&tab=calls" if keyboard else ""
    visit(page, viewer, f"#/calls?freq={HZ}{tab}")
    switch = page.get_by_role("checkbox", name="Include short and silent calls")

    def expect_list(indices: list[int]) -> None:
        settled(page)
        actual = [keys.index(key) for key in shown(page)]
        assert actual == indices, f"saw {actual}, expected {indices}"
        expect(page.locator("#view .hidden-count")).to_have_text(f"{9 - len(indices)} calls hidden")

    expect_list(visible)
    for indices in (every, visible):
        if keyboard:
            if not switch.evaluate("node => node === document.activeElement"):
                viewer.tab_to(page, switch)
            page.keyboard.press("Space")
        else:
            switch.click()
        until(
            page,
            "n => document.querySelectorAll('#view .rows [data-key]').length === n",
            arg=len(indices),
        )
        expect_list(indices)

    # The filter applies before a cursor is cut, not just to rows on the current page.
    params = {
        "limit": "2",
        "filter": json.dumps(
            {
                "kinds": ["call"],
                "frequencies": [{"hz": HZ}],
                "call_visibility": "visible",
            }
        ),
    }
    found = []
    for _ in range(5):
        response = page.request.get(viewer.url + "api/v1/search", params=params)
        assert response.ok, response.text()
        reply = response.json()
        found.extend(one["key"] for one in reply["items"])
        if not reply["after"]:
            break
        params["after"] = reply["after"]
    assert found == [keys[i] for i in visible]


def check(page: Page, viewer: Viewer) -> None:
    compare(page, viewer, keyboard=False)


def keyboard(page: Page, viewer: Viewer) -> None:
    compare(page, viewer, keyboard=True)
