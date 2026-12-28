"""Prove the independent channel timeline against invented calls in the viewer."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from playwright.sync_api import Locator, Page, expect

from tests.viewer.data import trunked
from tools.viewer.check_player import until
from tools.viewer.check_search import prepare, visit
from tools.viewer.run import Viewer

TITLE = "Channel and timeslot timeline"


def fixture(viewer: Viewer) -> list[dict[str, Any]]:
    made = trunked.recording("ex-channel-timeline")
    for at, channel, slot, length, label in (
        (0, 0, 1, 4, "EX-One"),
        (0.5, 0, 2, 3, "EX-Two"),
        (0, 1, 1, 8, "EX-Other"),
        (7, 1, None, None, "EX-Unknown"),
    ):
        made.add("calls", "dmr", at, channel, slot=slot, seconds=length,
                 status="no audio", source="EX-Radio", talkgroup=label, group=True)  # fmt: skip
    with TemporaryDirectory() as folder:
        trunked.install(viewer.pg, Path(folder), made)
    prepare(viewer)
    found = viewer.pg.execute(
        """SELECT e.t,e.freq_hz,c.slot,e.seconds,p.value,e.event_key,r.uid
        FROM event e JOIN call c ON c.event_id=e.id JOIN recording r ON r.id=e.recording_id
        JOIN event_party x ON x.event_id=e.id JOIN party p ON p.id=x.party_id
        WHERE r.path=%s AND p.scheme='dmr-group' ORDER BY e.t DESC""",
        (made.source["path"],),
    )
    calls = {
        label: {
            "activity": "call", "t": t.isoformat(), "freq_hz": freq, "slot": slot,
            "seconds": length, "label": label, "href": f"#/home?item={key}&rec={rec.hex}",
        }
        for t, freq, slot, length, label, key, rec in found
    }  # fmt: skip
    start = trunked.START.isoformat()
    # The caller supplies the traffic lane and the already matched call. An unrelated
    # grant on that same lane must not silently link to the closest call.
    target = {"activity": "grant", "freq_hz": 450_000_000, "slot": "1"}
    return [
        *calls.values(),
        {**target, "t": start, "label": "EX-One", "href": calls["EX-One"]["href"]},
        {**target, "t": (trunked.START + timedelta(seconds=6)).isoformat(), "label": "EX-Unlinked"},
        {"activity": "registration", "t": start, "freq_hz": 450_025_000, "slot": 1},
    ]


def mount(page: Page, rows: list[dict[str, Any]]) -> Locator:
    # This slice does not change the Trunked screen. Mount the shipped module in the
    # real viewer document, with its policy, styles, router and item panel intact.
    page.evaluate("""async rows => {
      const { trunkedTimeline } = await import('/screens/trunked-timeline.js');
      document.querySelector('#view > div').replaceChildren(await trunkedTimeline(rows));
    }""", rows)  # fmt: skip
    return page.get_by_role("region", name=TITLE)


def home(page: Page, viewer: Viewer) -> None:
    visit(page, viewer, "#/home?night=2025-01-05")
    expect(page.get_by_role("link", name="Daily summary")).to_be_visible()


def chart(timeline: Locator) -> Locator:
    return timeline.get_by_role("region", name="Timeline chart")


def _box(one: Locator) -> dict[str, float]:
    box = one.bounding_box()
    assert box is not None
    return box


def _aligned(plot: Locator) -> None:
    lane1 = plot.get_by_role("group", name="450.000 MHz · Slot 1", exact=True)
    lane2 = plot.get_by_role("group", name="450.000 MHz · Slot 2", exact=True)
    other = plot.get_by_role("group", name="450.0125 MHz · Slot 1", exact=True)
    first = _box(lane1.get_by_role("link", name="Call: EX-One"))
    second = _box(lane2.get_by_role("link", name="Call: EX-Two"))
    longest = _box(other.get_by_role("link", name="Call: EX-Other"))
    grant = _box(lane1.get_by_role("link", name="Grant: EX-One"))
    # One 8-second axis: same start on a second frequency, half a second later
    # on slot 2, and widths of four and three seconds respectively.
    assert abs(first["x"] - longest["x"]) < 1
    assert abs(second["x"] - first["x"] - longest["width"] / 16) < 1
    assert abs(first["width"] - longest["width"] / 2) < 1
    assert abs(second["width"] - longest["width"] * 3 / 8) < 1
    # A grant at precisely the call start is a point, and does not cover the call.
    assert abs(grant["x"] + grant["width"] / 2 - first["x"]) < 1
    assert first["y"] - grant["y"] >= grant["height"]
    assert grant["y"] < first["y"] < second["y"] < longest["y"]


def _opened(page: Page, group: str) -> None:
    panel = page.locator("#panel")
    expect(panel.get_by_role("heading", name=f"EX-Radio to {group}")).to_be_visible()
    expect(panel.get_by_role("heading", name="This call")).to_be_visible()
    page.go_back()
    until(page, "() => !location.hash.includes('item=')")
    expect(panel).to_be_hidden()


def check(page: Page, viewer: Viewer) -> None:
    rows = fixture(viewer)
    home(page, viewer)
    expect(mount(page, [])).to_contain_text("No calls or grants")
    timeline = mount(page, rows)
    plot = chart(timeline)
    _aligned(plot)
    plot.get_by_role("link", name="Grant: EX-One").click()
    _opened(page, "EX-One")
    expect(plot.get_by_role("link", name="Grant: EX-Unlinked")).to_have_count(0)
    expect(plot.get_by_role("group", name="450.0125 MHz · Slot not reported")).to_be_visible()
    expect(plot.get_by_role("group", name="450.025 MHz", exact=False)).to_have_count(0)


def keyboard(page: Page, viewer: Viewer) -> None:
    rows = fixture(viewer)
    home(page, viewer)
    timeline = mount(page, rows)
    bar = chart(timeline).get_by_role("link", name="Call: EX-Two")
    viewer.tab_to(page, bar)
    page.keyboard.press("Enter")
    _opened(page, "EX-Two")

    viewer.tab_to(page, timeline.get_by_text("Timeline as a table", exact=True))
    page.keyboard.press("Enter")
    events = timeline.get_by_role("table", name="Timeline events")
    expect(events.get_by_role("columnheader", name="Start (UTC)")).to_be_visible()
    expect(events.get_by_role("row").filter(has_text="EX-Two")).to_contain_text("00:00:00.500 UTC")
    expect(events.get_by_role("row").filter(has_text="EX-Two")).to_contain_text("3.0 s")
    expect(events.get_by_role("row").filter(has_text="EX-Unlinked")).to_contain_text("Not linked")
    expect(events.get_by_role("row").filter(has_text="EX-Unknown")).to_contain_text(
        "length unknown"
    )
    linked = events.get_by_role("link", name="Open linked call: Grant: EX-One")
    viewer.tab_to(page, linked)
    page.keyboard.press("Enter")
    _opened(page, "EX-One")
    expect(events).to_be_visible()
