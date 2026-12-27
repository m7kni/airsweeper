"""Inspect two invented runs of one pass and follow a marked line to the recording."""

from __future__ import annotations

import re
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

import psycopg
from playwright.sync_api import Page, expect

from tests.viewer.data import pictures, servers
from tools.viewer.run import Viewer


def viewer_settings(folder: Path, pg: psycopg.Connection) -> str:
    pictures.load(pg, folder)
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
    page.wait_for_function(
        "img => img.complete && img.naturalWidth === 640", arg=picture.element_handle()
    )


def _workbench(page: Page, keys: dict[str, str]) -> None:
    expect(page.get_by_role("heading", name="Signal workbench")).to_be_visible()
    address, query = urlsplit(page.url).fragment.split("?", 1)
    assert address == "/workbench"
    params = parse_qs(query)
    assert params["recording"] == [keys["recording"]] and params["key"] == [keys["1.1"]]
    assert params["first"] == ["25000000"] and params["samples"] == ["32000"]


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
    mark = page.locator(".picture-mark").first
    expect(mark).to_be_hidden()
    page.get_by_role("checkbox", name="Mark missing lines").check()
    expect(mark).to_be_visible()
    mark.click()
    _workbench(page, keys)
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
    page.keyboard.press("Enter")
    _workbench(page, keys)
    page.go_back()
    _image(page, "Second run", "1.2", keys["1.2"])
    page.keyboard.press("Control+Home")
