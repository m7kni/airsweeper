"""The Calls counters follow the list filters, not the conversation membership."""

from __future__ import annotations

import json

from playwright.sync_api import Page

from airsweeper import listen_conversations
from tests.viewer import data
from tools.viewer.check_calls import load
from tools.viewer.check_player import until
from tools.viewer.check_search import prepare, visit
from tools.viewer.run import Viewer

HZ = 161_250_000


def compare(page: Page, viewer: Viewer, tab: str) -> None:
    made = data.Recording("history", "EX-Example", data.CLOCK_CHANGE, HZ)
    # One ordinary call, two historical calls (one short), one on another channel.
    for n, seconds in enumerate((3, 3, 0.2, 3)):
        made.add("calls", "fm", n * 30, channel=int(n == 3), seconds=seconds, status="audio")
    load(viewer, made)
    with viewer.pg.transaction():
        viewer.pg.execute(
            """UPDATE call SET observed_encrypted=NULL, observed_available=NULL,
                historical_reason='accepted_without_observations'
            FROM event e WHERE e.id=call.event_id AND e.freq_hz IN (%s,%s) AND e.t>%s""",
            (HZ, HZ + 12_500, made.start),
        )
        listen_conversations.rebuild(viewer.pg, replica=True)
    prepare(viewer)
    for visibility, historical, hidden in (("all", 2, 0), ("visible", 1, 1)):
        given = {
            "frequencies": [{"hz": HZ}],
            "call_visibility": visibility,
            "historical": True,
        }
        reply = page.request.get(
            viewer.url + "api/v1/search/count", params={"filter": json.dumps(given)}
        )
        assert reply.ok, reply.text()
        assert reply.json() == {"state": "exact", "count": historical, "after": None}
        visit(page, viewer, f"#/calls?freq={HZ}&call_visibility={visibility}{tab}")
        until(
            page,
            """() => ['.hidden-count','.historical-count'].every(selector =>
                document.querySelector('#view ' + selector)?.dataset.state === 'exact')""",
        )
        assert page.locator("#view .hidden-count").inner_text().startswith(str(hidden))
        assert page.locator("#view .historical-count").inner_text().startswith(str(historical))


def check(page: Page, viewer: Viewer) -> None:
    compare(page, viewer, "")


def keyboard(page: Page, viewer: Viewer) -> None:
    compare(page, viewer, "&tab=calls")
