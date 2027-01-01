"""Exercise the existing viewer services through the controls that use them."""

from __future__ import annotations

import re
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import Locator, Page, expect

from tests.viewer.data import calls
from tools.viewer.check_calls import card, keys, line, load
from tools.viewer.check_edits import activate
from tools.viewer.check_pictures import viewer_settings as picture_settings
from tools.viewer.check_search import prepare, settled, shown, visit
from tools.viewer.run import Viewer

EDITS = True
viewer_settings = picture_settings
CALL_DATES = "from=2025-07-10T00:00Z&to=2025-07-12T00:00Z"


def _select(
    page: Page, viewer: Viewer, keyboard_only: bool, box: Locator, value: str, key: str
) -> None:
    if keyboard_only:
        viewer.tab_to(page, box, most=200)
        page.keyboard.press(key)
    else:
        box.select_option(value)


def _calls(page: Page, viewer: Viewer, keyboard_only: bool, key: dict[str, str]) -> None:
    press = activate(page, viewer, keyboard_only, most=350)
    visit(page, viewer, f"#/calls?{CALL_DATES}")
    settled(page)
    sort = page.get_by_role("combobox", name="Sort by")
    expect(sort, "Conversation sort is not exposed").to_be_visible()
    three, first = (key[f"ex-lamp-{part}.mp3"] for part in ("three", "one"))
    orders = (
        ("most_calls",)
        if keyboard_only
        else ("oldest", "longest", "shortest", "most_calls", "newest", "most_calls")
    )
    for order in orders:
        with page.expect_response(
            lambda response, order=order: (
                urlsplit(response.url).path == "/api/v1/calls/conversations"
                and parse_qs(urlsplit(response.url).query).get("sort") == [order]
            )
        ) as response:
            _select(page, viewer, keyboard_only, sort, order, "End")
        assert response.value.ok
        expect(page).to_have_url(re.compile(rf"[?&]sort={order}(?:&|$)"))
        settled(page)
        expected = [row["key"] for row in response.value.json()["items"]]
        expect(page.locator("#view .rows .conv")).to_have_count(len(expected))
        assert expected and shown(page) == expected
        if order == "most_calls":
            assert card(page, three).evaluate("row => row === row.parentElement.firstElementChild")
    page.reload()
    expect(sort).to_have_value("most_calls")
    settled(page)

    # Changing the order can submit a draft query too. Back restores both controls and the list.
    original, original_rows = page.url, shown(page)
    query = page.get_by_role("searchbox", name="Search the calls", exact=True)
    if keyboard_only:
        viewer.tab_to(page, query)
        page.keyboard.insert_text("lantern")
    else:
        query.fill("lantern")
    _select(page, viewer, keyboard_only, sort, "newest", "Home")
    expect(page).to_have_url(re.compile(r"[?&]q=lantern&sort=newest$"))
    settled(page)
    searched, searched_rows = page.url, shown(page)
    assert searched_rows == [three]

    def back() -> None:
        page.go_back()
        expect(page).to_have_url(original)
        expect(sort).to_have_value("most_calls")
        expect(query).to_have_value("")
        settled(page)
        assert shown(page) == original_rows

    back()
    page.go_forward()
    expect(page).to_have_url(searched)
    expect(sort).to_have_value("newest")
    expect(query).to_have_value("lantern")
    settled(page)
    assert shown(page) == searched_rows
    back()

    press(page.get_by_role("checkbox", name="Has transcript", exact=True))
    expect(page).to_have_url(re.compile(r"[?&]has=transcript(?:&|$)"))
    settled(page)
    expect(card(page, three)).to_have_count(1)
    expect(card(page, key["ex-night-early.mp3"])).to_have_count(0)
    expect(sort).to_have_value("most_calls")
    press(page.get_by_role("link", name="Open in Search"))
    settled(page)
    assert "sort=" not in page.url and shown(page) == [three]

    visit(page, viewer, f"#/calls?{CALL_DATES}&call_visibility=all&item={first}")
    expect(line(page, three)).to_be_visible()
    settled(page)
    with (
        page.expect_response(lambda reply: urlsplit(reply.url).path == "/api/v1/changes") as split,
        page.expect_response(
            lambda reply: urlsplit(reply.url).path == "/api/v1/calls/conversations"
        ) as regrouped,
    ):
        press(line(page, three).get_by_role("button", name="Split conversation here"))
    assert split.value.ok
    assert regrouped.value.ok
    groups = [
        {member["key"] for member in row["members"]} for row in regrouped.value.json()["items"]
    ]
    assert any(three in group and first not in group for group in groups), (
        "Split did not regroup the list"
    )
    expect(page.locator("#toast")).to_contain_text("1 of 1 changed")
    expect(line(page, first)).to_be_visible()
    expect(line(page, three)).to_have_count(0)
    settled(page)
    expect(card(page, three)).to_have_count(1)
    assert not card(page, three).evaluate(
        "(row, first) => row.dataset.keys.split(' ').includes(first)", first
    )
    # The earlier conversation can join the split-off part back without reopening the page.
    press(page.get_by_role("button", name="Merge with next", exact=True))
    dialog = page.get_by_role("dialog", name="Merge with next conversation?")
    press(dialog.get_by_role("button", name="Merge", exact=True))
    expect(line(page, three)).to_contain_text("Manually joined")
    press(page.locator("#toast").get_by_role("button", name="Undo", exact=True))
    expect(line(page, three)).to_have_count(0)
    visit(page, viewer, f"#/calls?{CALL_DATES}&item={three}")
    expect(line(page, three)).to_contain_text("Starts a conversation by hand")
    expect(line(page, first)).to_have_count(0)


def _search(page: Page, viewer: Viewer, keyboard_only: bool, key: dict[str, str]) -> None:
    press = activate(page, viewer, keyboard_only)
    visit(page, viewer, f"#/search?{CALL_DATES}&kind=call")
    settled(page)
    sort = page.get_by_role("combobox", name="Sort by")
    _select(page, viewer, keyboard_only, sort, "shortest", "End")
    expect(page).to_have_url(re.compile(r"[?&]sort=shortest(?:&|$)"))
    settled(page)
    press(page.get_by_role("checkbox", name="Has transcript", exact=True))
    expect(page).to_have_url(re.compile(r"[?&]has=transcript(?:&|$)"))
    settled(page)
    assert shown(page) == [key["ex-lamp-three.mp3"]]
    expect(sort).to_have_value("shortest")

    press(page.get_by_role("button", name="Save this search"))
    dialog = page.get_by_role("dialog", name="Save this search")
    expect(dialog.get_by_role("textbox", name="Name")).to_be_focused()
    page.keyboard.insert_text("Example watch")
    page.keyboard.press("Enter")
    expect(page.locator("#toast")).to_contain_text("Search saved")
    visit(page, viewer, "#/tags?tab=saved")
    old = page.get_by_role("link", name="Example watch", exact=True)
    href = old.get_attribute("href")
    press(page.get_by_role("button", name="Rename saved search Example watch"))
    dialog = page.get_by_role("dialog", name="Rename saved search")
    expect(dialog.get_by_role("textbox", name="Name")).to_have_value("Example watch")
    page.keyboard.insert_text("Example renamed watch")
    page.keyboard.press("Enter")
    renamed = page.get_by_role("link", name="Example renamed watch", exact=True)
    assert href
    expect(renamed).to_have_attribute("href", href)
    press(renamed)
    expect(sort).to_have_value("shortest")
    expect(page.get_by_role("checkbox", name="Has transcript", exact=True)).to_be_checked()
    settled(page)
    assert shown(page) == [key["ex-lamp-three.mp3"]]


def _pictures(page: Page, viewer: Viewer, keyboard_only: bool) -> None:
    press = activate(page, viewer, keyboard_only)
    visit(page, viewer, "#/pictures")
    gallery = page.get_by_role("region", name="Recent pictures")
    expect(gallery.get_by_text("SSTV", exact=False)).to_be_visible()
    press(page.get_by_role("checkbox", name="Checked pictures only"))
    press(page.get_by_role("button", name="Apply picture filters"))
    expect(gallery.get_by_text("SSTV", exact=False)).to_have_count(0)
    expect(gallery.get_by_text("meteor hrpt", exact=False)).to_have_count(3)

    press(page.get_by_role("link", name="Clear picture filters"))
    for name, value in (("Picture source", "SSTV"), ("Picture channel", "2")):
        box = page.get_by_label(name, exact=True)
        if keyboard_only:
            viewer.tab_to(page, box, most=200)
            page.keyboard.insert_text(value)
        else:
            box.fill(value)
        press(page.get_by_role("button", name="Apply picture filters"))
        if name == "Picture source":
            expect(gallery.get_by_text("SSTV", exact=False)).to_be_visible()
            expect(gallery.get_by_text("meteor hrpt", exact=False)).to_have_count(0)
            press(page.get_by_role("link", name="Clear picture filters"))
        else:
            expect(gallery.get_by_role("link", name="Channel 2")).to_have_count(1)
            expect(gallery.get_by_role("link", name="Channel 1")).to_have_count(0)

    if not keyboard_only:
        page.get_by_label("From date", exact=True).fill("2025-10-26")
        press(page.get_by_role("button", name="Apply picture filters"))
        expect(page.get_by_text("No pictures match these filters.")).to_be_visible()
        page.get_by_label("From date", exact=True).fill("2025-10-25")
        page.get_by_label("Through date", exact=True).fill("2025-10-25")
        press(page.get_by_role("button", name="Apply picture filters"))
        expect(gallery.get_by_role("link", name="Channel 2")).to_have_count(1)

    press(page.get_by_role("button", name="Full resolution", exact=True))
    dialog = page.get_by_role("dialog", name="Full resolution")
    picture = dialog.get_by_role("img")
    expect(picture).to_have_attribute("width", "640")
    page.keyboard.press("+")
    expect(picture).to_have_attribute("width", "1280")
    page.keyboard.press("-")
    expect(picture).to_have_attribute("width", "640")
    if not keyboard_only:
        dialog.get_by_role("region").hover()
        page.mouse.wheel(0, -120)
        expect(picture).to_have_attribute("width", "1280")
    press(dialog.get_by_role("button", name="Fit picture"))
    assert dialog.get_by_role("region").evaluate(
        "pane => pane.scrollWidth <= pane.clientWidth && pane.scrollHeight <= pane.clientHeight"
    )
    page.keyboard.press("Escape")


def _run(page: Page, viewer: Viewer, keyboard_only: bool) -> None:
    load(viewer, *calls.recordings())
    key = keys(viewer)
    calls.transcripts(viewer.pg, key)
    prepare(viewer)
    _calls(page, viewer, keyboard_only, key)
    _search(page, viewer, keyboard_only, key)
    _pictures(page, viewer, keyboard_only)


def check(page: Page, viewer: Viewer) -> None:
    _run(page, viewer, False)


def keyboard(page: Page, viewer: Viewer) -> None:
    _run(page, viewer, True)
