"""Filter the same checked reports and picture previews with pointer and keyboard controls."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import urlsplit

import psycopg
from playwright.sync_api import Page, expect

from tests.viewer.data import pictures, servers
from tests.viewer.data import report_pictures as data
from tools.viewer.check_player import until
from tools.viewer.run import Viewer


def viewer_settings(folder: Path, pg: psycopg.Connection) -> str:
    data.load(pg, folder)
    with data.legacy(folder) as client:
        answer = client.get("/api/messages", params=data.bounds())
        assert answer.status_code == 200
        assert [row["utc"] for row in answer.json()["pictures"]] == [
            data.stamp(i) for i in range(11, 3, -1)
        ]
    # The synchronous browser driver owns this thread's event loop.
    with ThreadPoolExecutor(max_workers=1) as worker:
        worker.submit(pictures.catalogue, pg.info.dsn, servers.as_reader(pg.info.dsn)).result()
    return pictures.ROOT


def _check(page: Page, viewer: Viewer, *, keys_only: bool) -> None:
    missing, recording = viewer.pg.execute(
        "SELECT e.event_key,r.uid FROM event e JOIN recording r ON r.id=e.recording_id WHERE e.t=%s",
        (data.stamp(data.MISSING),),
    ).fetchone()
    viewer.expected.add(f"404 for /api/v1/pictures/{recording.hex}/{missing}/image")
    page.goto(f"{viewer.url}#/messages?tab=reports&recording={recording.hex}")
    gallery = page.get_by_role("region", name="Satellite pictures")
    expect(gallery).to_be_hidden()
    form = page.get_by_role("form", name="Filter messages")
    high_label = "High (Hz, inclusive)"
    for label, value in (
        ("Protocol", "LRPT"),
        ("From (UTC)", data.stamp(2)[:19]),
        ("Before (UTC)", data.stamp(20)[:19]),
        ("Low (Hz)", str(data.LOW)),
        (high_label, str(data.HIGH)),
    ):
        box = form.get_by_label(label, exact=True)
        if keys_only:
            viewer.tab_to(page, box)
            page.keyboard.type(value)
        else:
            box.fill(value)
    checked = form.get_by_label("Check", exact=True)
    apply = form.get_by_role("button", name="Apply filters")
    if keys_only:
        viewer.tab_to(page, checked)
        page.keyboard.press("End")
        viewer.tab_to(page, apply)
        page.keyboard.press("Enter")
    else:
        checked.select_option("clear")
        apply.click()

    def shown(newest: int) -> None:
        # Compare the DOM, not the URL or the viewer's reply, with the snapshot's bounds.
        tiles = gallery.get_by_role("figure")
        expect(tiles).to_have_count(8)
        expect(tiles.first.locator("time")).to_have_attribute("datetime", data.stamp(newest))
        assert tiles.locator("time").evaluate_all("nodes => nodes.map(node => node.dateTime)") == [
            data.stamp(i) for i in range(newest, newest - 8, -1)
        ]
        rows = page.get_by_role("table", name="Protocol reports").locator(
            "tbody td:first-child time"
        )
        expect(rows).to_have_count(newest - 1)
        assert rows.evaluate_all("nodes => nodes.map(node => node.dateTime)") == [
            data.stamp(i) for i in range(newest, 1, -1)
        ]
        missing_tile = tiles.nth(newest - data.MISSING)
        expect(missing_tile.get_by_text("Picture unavailable", exact=True)).to_be_visible()
        expect(missing_tile.get_by_role("link")).to_have_count(0)

    shown(11)
    largest = gallery.get_by_role("figure").first
    thumbnail = largest.get_by_role("img")
    until(page, "img => img.complete && img.naturalWidth === 320", arg=thumbnail.element_handle())
    full_size = largest.get_by_role("link", name="Open full-size LRPT picture", exact=False)
    href = full_size.get_attribute("href")
    with page.expect_response(lambda reply: urlsplit(reply.url).path == href) as response:
        if keys_only:
            viewer.tab_to(page, full_size)
            page.keyboard.press("Enter")
        else:
            full_size.click()
    assert response.value.ok and response.value.headers["content-type"] == "image/png"
    page.wait_for_url(f"**{href}", wait_until="load")
    until(page, "() => document.images[0]?.naturalWidth === 400")
    page.go_back()
    shown(11)
    high = form.get_by_label(high_label, exact=True)
    expect(high).to_have_value(str(data.HIGH))
    if keys_only:
        viewer.tab_to(page, high)
        page.keyboard.press("ArrowDown")
        viewer.tab_to(page, apply)
        page.keyboard.press("Enter")
    else:
        high.fill(str(data.HIGH - 1))
        apply.click()
    shown(10)


def check(page: Page, viewer: Viewer) -> None:
    _check(page, viewer, keys_only=False)


def keyboard(page: Page, viewer: Viewer) -> None:
    _check(page, viewer, keys_only=True)
