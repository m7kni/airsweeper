"""Take a type to Search and match just one retained example, using invented signals."""

from __future__ import annotations

import os
from pathlib import Path
from uuid import uuid4

import numpy as np
from playwright.sync_api import Page, expect
from psycopg.types.json import Jsonb

from airsweeper import synth
from airsweeper.viewer import migrate
from airsweeper.viewer.import_artemis import import_artemis
from airsweeper.viewer.references import entries
from airsweeper.viewer.settings import Root
from airsweeper.web import plates
from tests.viewer.data.artemis import snapshot
from tools.viewer.check_player import until
from tools.viewer.check_search import prepare, settled, visit
from tools.viewer.run import Viewer

EDITS = True


def viewer_settings(folder: Path, pg) -> str:
    examples = folder / "examples"
    examples.mkdir(exist_ok=True)
    with pg.transaction():
        migrate.apply(pg, "edit")
        import_artemis(pg, snapshot(examples), "Local edition", Root("gallery", examples))
    wave = synth.generators()["dmr"].make(np.random.default_rng(34), 2)
    (examples / "sample.wav").write_bytes(plates.wav(wave.real, 48000))
    (examples / "shape.png").write_bytes(plates.plot(wave, 128, 350))
    return f"[viewer.roots.examples]\nprefix='gallery'\nfolder='{examples}'\n"


def saved(viewer: Viewer) -> str:
    entry, audio, picture = uuid4(), uuid4(), uuid4()
    detail = {
        "name": "Garden radio",
        "count": 6,
        "description": "A two-tone pattern",
        "measurements": {"Width": "5 kHz"},
        "examples": [
            {"files": {"audio": str(audio), "burst": str(picture)}, "caption": "First burst"},
            {"files": {}, "caption": "Second burst"},
        ],
    }
    viewer.pg.execute(
        "INSERT INTO viewer.catalogue_entry(id,source,slug,detail) VALUES(%s,'Notebook','garden',%s)",
        (entry, Jsonb(detail)),
    )
    for key, name in ((audio, "sample.wav"), (picture, "shape.png")):
        viewer.pg.execute(
            "INSERT INTO viewer.catalogue_file VALUES(%s,%s,%s,%s)",
            (key, entry, "gallery/" + name, key),
        )
    return str(entry)


def _comparison(page: Page, title: str) -> None:
    page.get_by_text("Compare examples", exact=True).click()
    choice = page.get_by_label("Compare with", exact=True)
    choice.select_option("type:dmr")
    expect(choice.locator("option").filter(has_text="Test chirps")).to_have_count(0)
    for name in (title, "DMR"):
        image = page.get_by_role("img", name=f"{name} waterfall")
        image.scroll_into_view_if_needed()
        expect(image).to_have_js_property("complete", True)
        assert image.evaluate("img => img.naturalWidth") > 0
        assert page.get_by_label(f"{name} audio").evaluate(
            "async a => {a.muted=true; await a.play(); a.pause(); return a.duration > 0;}"
        )


def _artemis(page: Page, viewer: Viewer) -> None:
    visit(page, viewer, "#/catalogue")
    page.get_by_text("Artemis measurements", exact=True).click()
    found = page.get_by_role("link", name="Test pulses")
    for label, match, miss in (
        ("Frequency (Hz)", "151000000", "160000000"),
        ("Bandwidth (Hz)", "12000", "9000"),
        ("Autocorrelation period (ms)", "2.5", "8"),
    ):
        control = page.get_by_label(label, exact=True)
        control.fill(miss)
        expect(found).to_have_count(0)
        control.fill(match)
        expect(found).to_be_visible()
    modulation = page.get_by_role("combobox", name="Modulation")
    modulation.select_option("FM")
    expect(found).to_have_count(0)
    modulation.select_option("PSK")
    page.reload()
    expect(page.get_by_role("article")).to_have_count(1)
    if folder := os.getenv("CATALOGUE_SHOTS"):
        page.screenshot(path=Path(folder) / f"filters-{viewer.theme}.png", full_page=True)
    found.click()
    _comparison(page, "Test pulses")
    expect(page.get_by_text("Needs a match", exact=True)).to_have_count(0)
    if folder := os.getenv("CATALOGUE_SHOTS"):
        page.screenshot(path=Path(folder) / f"artemis-{viewer.theme}.png", full_page=True)


def check(page: Page, viewer: Viewer) -> None:
    prepare(viewer)
    _artemis(page, viewer)
    entry = saved(viewer)
    [site] = entries(
        "sondehub", {"test": {"station_name": "Example launch site", "position": [0, 0]}}
    )
    viewer.pg.execute(
        "INSERT INTO viewer.catalogue_entry(id,source,slug,detail) VALUES(%s,%s,%s,%s)", site
    )
    visit(page, viewer, "#/catalogue")
    box = page.get_by_role("searchbox", name="Find a signal")
    dmr = page.get_by_role("link", name="DMR", exact=True)
    for query in ("450,000,000", "450000000", "450 062 500 Hz", "450.0625 MHz"):
        box.fill(query)
        expect(dmr, f"Type guide should find DMR for {query}").to_be_visible()
    box.fill("450,062,501")
    expect(dmr).to_have_count(0)
    box.clear()
    page.get_by_role("combobox", name="Show", exact=True).select_option("unlinked")
    page.get_by_role("link", name="Garden radio").click()
    assert entry in page.url
    expect(page.get_by_role("img", name="One burst")).to_have_js_property("complete", True)
    assert page.locator("figure img").evaluate("img => img.naturalWidth") > 0
    assert page.locator("main audio").evaluate(
        "async a => {a.muted=true; await a.play(); a.pause(); return a.duration > 0;}"
    )
    _comparison(page, "Garden radio")
    if folder := os.getenv("CATALOGUE_SHOTS"):
        page.screenshot(path=Path(folder) / f"catalogue-{viewer.theme}.png", full_page=True)
    page.get_by_text("Compare examples", exact=True).click()
    expect(page.locator("main audio")).to_have_count(1)
    page.get_by_role("button", name="Favourite").click()
    expect(page.get_by_role("button", name="Favourite")).to_have_attribute("aria-pressed", "true")
    page.get_by_role("button", name="Name and note").click()
    page.get_by_label("Your name for this signal").fill("Green shed")
    page.get_by_label("Your note").fill("Check the longer burst")
    page.get_by_role("button", name="Save", exact=True).click()
    expect(page.get_by_role("heading", name="Green shed")).to_be_visible()
    page.get_by_role("button", name="Match to item").first.click()
    picker = page.get_by_role("dialog", name="Match this example")
    picker.get_by_label("Search items").fill("type:pocsag")
    picker.get_by_role("button", name="Find items").click()
    picker.get_by_role("radio").first.check()
    chosen = picker.get_by_role("link", name="Inspect item").first.get_attribute("href")
    assert chosen
    from urllib.parse import parse_qs, urlsplit

    item = parse_qs(urlsplit(chosen).fragment.partition("?")[2])
    key = item["item"][0]
    assert viewer.pg.execute(
        """SELECT p.name FROM event e JOIN protocol p ON e.protocol_id=p.id
        JOIN recording r ON r.id=e.recording_id WHERE e.event_key=%s AND r.uid=%s""",
        (key, item["rec"][0]),
    ).fetchone() == ("pocsag",)
    page.get_by_role("button", name="Confirm match").click()
    matched = page.get_by_role("link", name="Open matched item")
    expect(matched).to_be_visible()
    page.reload()
    expect(matched).to_have_count(1)
    assert matched.get_attribute("href") == chosen
    expect(page.get_by_text("Needs a match", exact=True)).to_have_count(1)
    expect(page.get_by_text("Check the longer burst")).to_be_visible()
    expect(page.locator("main audio")).to_have_count(1)
    page.get_by_role("link", name="All entries").click()
    page.get_by_role("combobox", name="Show", exact=True).select_option("star")
    expect(page.get_by_role("article")).to_have_count(1)
    expect(page.get_by_role("link", name="Green shed")).to_be_visible()
    page.get_by_role("combobox", name="Show", exact=True).select_option("")
    # A name outside the first catalogue page is still found by the index search.
    box.fill("Example launch site")
    page.get_by_role("link", name="Example launch site").click()
    until(page, "document.body.innerText.includes('CC BY-SA 2.0')")
    expect(page.get_by_role("button", name="Name and note")).to_have_count(0)


def keyboard(page: Page, viewer: Viewer) -> None:
    prepare(viewer)
    visit(page, viewer, "#/catalogue")
    box = page.get_by_role("searchbox", name="Find a signal")
    box.wait_for()
    page.keyboard.press("/")
    expect(box).to_be_focused()
    page.keyboard.type("dmr")
    viewer.tab_to(page, page.get_by_role("link", name="DMR", exact=True))
    page.keyboard.press("Enter")
    expect(page.get_by_role("img", name="Signal pattern")).to_be_visible()
    target = page.get_by_role("link", name="All in Search")
    viewer.tab_to(page, target)
    page.keyboard.press("Enter")
    settled(page)
    assert "type=dmr" in page.url and "routine=yes" in page.url
    expect(page.locator("#view .rows [data-key]").first).to_be_visible()
    page.go_back()
    expect(target).to_be_focused()
    page.go_back()
    expect(box).to_have_value("dmr")
    expect(page.get_by_role("link", name="DMR", exact=True)).to_be_focused()
    page.reload()
    expect(box).to_have_value("dmr")
    viewer.tab_to(page, page.get_by_role("link", name="DMR", exact=True))
    page.keyboard.press("Enter")
    target = page.get_by_role("link", name="Open SigIDWiki (external)")
    expect(target).to_have_attribute("rel", "noopener noreferrer")
    assert (target.get_attribute("href") or "").startswith("https://www.sigidwiki.com/wiki/")
    compare = page.get_by_text("Compare examples", exact=True)
    viewer.tab_to(page, compare)
    page.keyboard.press("Enter")
    choice = page.get_by_label("Compare with", exact=True)
    expect(choice).to_be_visible()
    viewer.tab_to(page, choice)
    page.keyboard.type("Test pulses")
    expect(page.get_by_label("Test pulses audio")).to_be_visible()
    page.keyboard.press("Shift+Tab")
    expect(compare).to_be_focused()
    page.keyboard.press("Space")
    expect(choice).to_have_count(0)
