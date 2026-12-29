"""Inspect two invented runs of one pass and follow a marked line to the recording."""

from __future__ import annotations

import os
import re
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

import psycopg
from playwright.sync_api import Locator, Page, expect

from tests.viewer.data import RATE, pictures, servers
from tools.viewer.check_player import until
from tools.viewer.run import Viewer


def viewer_settings(folder: Path, pg: psycopg.Connection) -> str:
    pictures.load(pg, folder, amateur=True)
    # The synchronous browser driver already owns the event loop of this thread.
    with ThreadPoolExecutor(max_workers=1) as worker:
        worker.submit(pictures.catalogue, pg.info.dsn, servers.as_reader(pg.info.dsn)).result()
    return pictures.ROOT


def _open(page: Page, viewer: Viewer) -> dict[str, str]:
    rows = viewer.pg.execute("""SELECT p.version,p.key,p.recording
        FROM viewer_derived.picture p ORDER BY p.version""").fetchall()
    keys = {version: key for version, key, _ in rows}
    recording = rows[0][2].hex
    page.goto(viewer.url + "#/pictures?" + urlencode({"recording": recording, "key": keys["1.1"]}))
    expect(page.get_by_role("heading", name="Satellite pictures")).to_be_visible()
    expect(page.get_by_role("heading", name="Recent pictures")).to_be_visible()
    figure = page.get_by_role("figure", name="Selected run")
    for text in ("meteor hrpt", "123.450 MHz", "Sat 25 Oct 2025", "30 checked frames"):
        expect(figure.get_by_text(text, exact=False)).to_be_visible()
    return keys | {"recording": recording}


def _image(page: Page, run: str, version: str, key: str, view: str = "colour") -> None:
    figure = page.get_by_role("figure", name=run)
    expect(figure.get_by_text(version, exact=True)).to_be_visible()
    picture = figure.get_by_role("img")
    expect(picture).to_have_attribute("src", re.compile(f"/{key}/image\\?view={view}\\b"))
    until(
        page,
        "img => img.complete && img.naturalWidth === 640",
        arg=picture.element_handle(),
    )


def _workbench(
    page: Page, keys: dict[str, str], follow: Callable[[], None], *, line: bool = False
) -> None:
    recording = keys["recording"]
    first, samples = pictures.MARK["first"], pictures.MARK["samples"]
    overlay = f"/api/v1/recordings/{recording}/overlay"
    with page.expect_response(
        lambda reply: urlsplit(reply.url).path == overlay, timeout=10_000
    ) as seen:
        follow()
        expect(page.get_by_role("heading", name="Signal workbench")).to_be_visible()
        address, query = urlsplit(page.url).fragment.split("?", 1)
        assert address == "/workbench"
        want = {"recording": [recording], "key": [keys["1.1"]]}
        if line:
            want |= {"first": [str(first)], "samples": [str(samples)]}
        assert parse_qs(query) == want
        expect(
            page.get_by_role("group", name="Waterfall", exact=True),
            "Picture link must open a working waterfall",
        ).to_be_visible()
    reply = seen.value
    assert reply.ok, "Workbench did not load the recording's overlay"
    if line:
        asked = parse_qs(urlsplit(reply.url).query)
        # The overlay API takes seconds, measured from the start of the recording.
        bounds = [round(float(asked[name][0]) * RATE) for name in ("first", "stop")]
        assert bounds == [first, first + samples], "Workbench did not request the marked samples"
    else:
        expect(page.get_by_role("table", name="Visible items")).to_contain_text("10 s")


def _recording_link(page: Page) -> Locator:
    return page.get_by_role("figure", name="First run").get_by_role("link", name="Open recording")


def check(page: Page, viewer: Viewer) -> None:
    # No eligible pictures in this copy, even though it has a previously built catalogue.
    viewer.pg.execute(
        "UPDATE radio.event SET encrypted=true WHERE id IN (SELECT event FROM viewer_derived.picture)"
    )
    page.goto(viewer.url + "#/pictures")
    expect(page.get_by_role("heading", name="No pictures have been decoded")).to_be_visible()
    viewer.pg.execute(
        "UPDATE radio.event SET encrypted=false WHERE id IN (SELECT event FROM viewer_derived.picture)"
    )
    keys = _open(page, viewer)
    _image(page, "Selected run", "1.1", keys["1.1"])
    selected = page.get_by_role("figure", name="Selected run")
    for text in ("Example orbiter", "999999", "43°"):
        expect(selected).to_contain_text(text)
    selected.get_by_role("button", name="Full resolution").click()
    box = page.get_by_role("dialog", name="Full resolution")
    zoom = box.get_by_role("button", name="Zoom in")
    zoom.click()
    zoom.click()
    expect(box.get_by_role("img")).to_have_attribute("width", "2560")
    pane = box.get_by_role("region")
    pane.focus()
    page.keyboard.press("ArrowRight")
    until(page, "pane => pane.scrollLeft > 0", arg=pane.element_handle())
    if folder := os.getenv("EDIT_SHOTS"):
        page.screenshot(path=Path(folder) / f"lightbox-{viewer.theme}.png")
    box.get_by_role("button", name="Actual size").click()
    expect(box.get_by_role("img")).to_have_attribute("width", "640")
    with page.expect_download() as download:
        box.get_by_role("link", name="Download PNG").click()
    png = download.value.path().read_bytes()
    assert png.startswith(b"\x89PNG") and pictures.MEMO.encode() not in png
    page.keyboard.press("Escape")
    expect(selected.get_by_role("button", name="Full resolution")).to_be_focused()
    expect(page.get_by_text("SSTV", exact=False).first).to_be_visible()
    page.get_by_role("combobox", name="Channel", exact=True).select_option(label="Channel 2")
    _image(page, "Selected run", "2.0", keys["2.0"])
    page.get_by_role("combobox", name="Channel", exact=True).select_option(label="Channel 1")
    page.get_by_role("combobox", name="Colour view").select_option(label="Light")
    _image(page, "Selected run", "1.1", keys["1.1"], "light")
    page.get_by_role("combobox", name="Colour view").select_option(label="Heat")
    _image(page, "Selected run", "1.1", keys["1.1"], "heat")
    page.get_by_role("combobox", name="Colour view").select_option(label="Colour")
    page.get_by_role("combobox", name="Compare with").select_option(keys["1.2"])
    _image(page, "First run", "1.1", keys["1.1"])
    _image(page, "Second run", "1.2", keys["1.2"])
    _workbench(page, keys, _recording_link(page).click)
    page.go_back()
    _image(page, "Second run", "1.2", keys["1.2"])
    mark = page.locator(".picture-mark").first
    expect(mark).to_be_hidden()
    page.get_by_role("checkbox", name="Mark missing lines").check()
    expect(mark).to_be_visible()
    _workbench(page, keys, mark.click, line=True)
    page.go_back()
    _image(page, "Second run", "1.2", keys["1.2"])


def keyboard(page: Page, viewer: Viewer) -> None:
    keys = _open(page, viewer)
    channel = page.get_by_role("combobox", name="Channel", exact=True)
    viewer.tab_to(page, channel)
    page.keyboard.press("End")
    _image(page, "Selected run", "2.0", keys["2.0"])
    page.keyboard.press("Home")
    viewer.tab_to(page, page.get_by_role("combobox", name="Colour view"))
    page.keyboard.press("ArrowDown")
    _image(page, "Selected run", "1.1", keys["1.1"], "light")
    page.keyboard.press("Home")
    viewer.tab_to(page, page.get_by_role("combobox", name="Compare with"))
    page.keyboard.press("End")
    _image(page, "Second run", "1.2", keys["1.2"])
    viewer.tab_to(page, page.get_by_role("checkbox", name="Mark missing lines"))
    page.keyboard.press("Space")
    mark = page.get_by_role("figure", name="First run").get_by_role(
        "link", name="Line 144 in the recording"
    )
    viewer.tab_to(page, mark)
    _workbench(page, keys, lambda: page.keyboard.press("Enter"), line=True)
    page.go_back()
    _image(page, "Second run", "1.2", keys["1.2"])
    viewer.tab_to(page, _recording_link(page))
    _workbench(page, keys, lambda: page.keyboard.press("Enter"))
    page.keyboard.press("Control+Home")
