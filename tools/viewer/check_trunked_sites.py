"""Follow a site broadcast and its reported neighbour channel in the viewer."""

from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import parse_qs, urlencode

from playwright.sync_api import Locator, Page, expect

from tests.viewer.data import trunked
from tests.viewer.test_trunked_topology import DATES, topology_recording
from tools.viewer.check_search import prepare
from tools.viewer.run import Viewer


def _open(page: Page, viewer: Viewer) -> Locator:
    with TemporaryDirectory() as scratch:
        trunked.install(viewer.pg, Path(scratch), topology_recording())
    prepare(viewer)
    page.goto(viewer.url + "#/trunked?" + urlencode(DATES))
    nav = page.get_by_role("navigation", name="Trunked radio views")
    return nav.get_by_role("link", name="Sites & Neighbours", exact=True)


def _tetra(page: Page) -> Locator:
    site = page.get_by_role("listitem").filter(
        has=page.get_by_role("heading", name="TETRA · Location area 4", exact=True)
    )
    expect(site.get_by_text("1 / 2", exact=True)).to_be_visible()
    expect(site.get_by_text("Site 3 · MCC/MNC 1/2 · Location area 8 · Carrier 15")).to_be_visible()
    return site


def check(page: Page, viewer: Viewer) -> None:
    _open(page, viewer).click()
    site = _tetra(page)
    neighbour = site.get_by_role("listitem").get_by_role("link")
    neighbour.click()
    tabs = page.get_by_role("navigation", name="Trunked radio views")
    expect(tabs.get_by_role("link", name="Channels", exact=True)).to_have_attribute(
        "aria-current", "page"
    )
    expect(page.get_by_text("No matching trunked activity", exact=True)).to_be_visible()
    page.go_back()
    expect(_tetra(page)).to_be_visible()
    dmr = page.get_by_role("heading", name="DMR · Site 2", exact=True)
    expect(dmr).to_be_visible()
    expect(page.get_by_text("Site 1 · Rest slot 6", exact=True)).to_be_visible()


def keyboard(page: Page, viewer: Viewer) -> None:
    viewer.tab_to(page, _open(page, viewer))
    page.keyboard.press("Enter")
    frame = _tetra(page).get_by_role("link", name="network-broadcast", exact=True)
    viewer.tab_to(page, frame)
    page.keyboard.press("Enter")
    expect(page.get_by_role("heading", name="Signal workbench", level=1)).to_be_visible()
    saved = viewer.pg.execute("""SELECT e.event_key,r.uid FROM event e
        JOIN recording r ON r.id=e.recording_id WHERE e.frame_type='network-broadcast'""").fetchone()
    assert saved is not None
    key, recording = saved
    assert parse_qs(page.url.split("?", 1)[1]) == {"recording": [recording.hex], "key": [key]}
    expect(
        page.get_by_role("table", name="Visible items").get_by_role(
            "button", name="TETRA control at 6 s", exact=True
        )
    ).to_be_visible()
    page.go_back()
    expect(_tetra(page)).to_be_visible()
