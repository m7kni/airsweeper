"""Triage invented results beside a drawer and keep played calls beyond the tab."""

import re
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import Page, expect

from tests.viewer.data import calls
from tools.viewer.check_calls import keys as call_keys
from tools.viewer.check_calls import load
from tools.viewer.check_edits import activate
from tools.viewer.check_player import (
    open_queue,
    play,
    player,
    queue,
    reaches,
    shut,
    times,
    tone,
    where,
)
from tools.viewer.check_search import prepare, rows, settled, shown, visit
from tools.viewer.run import Viewer

EDITS = True
SOUND = True


def triage(page: Page, viewer: Viewer, keys: bool) -> None:
    load(viewer, *calls.recordings())
    prepare(viewer)
    key = call_keys(viewer)
    assert viewer.audio
    for name in ("ex-night-early.mp3", "ex-night-late.mp3"):
        tone(viewer.audio / name, 30)
    # Exercise the same copy fallback as a viewer served without a clipboard API.
    page.add_init_script("Object.defineProperty(navigator, 'clipboard', { value: undefined });")
    page.set_viewport_size({"width": 1280, "height": 900})
    press = activate(page, viewer, keys, most=350)
    visit(page, viewer, "#/search?kind=message&type=pocsag")
    settled(page)
    first, second, *_ = shown(page)
    filters = page.locator("#view .filters")
    expect(filters).to_have_attribute("open", "")
    press(rows(page).first)
    panel = page.locator("#panel")
    expect(panel).to_be_visible()
    assert not filters.evaluate("node => node.open"), (
        "Opening Details must collapse the filter rail"
    )
    result = rows(page).first.bounding_box()
    drawer = panel.bounding_box()
    assert result and drawer and result["width"] > 500, (
        result,
        drawer,
        filters.evaluate("node => getComputedStyle(node.parentElement).gridTemplateColumns"),
    )
    assert result["x"] + result["width"] <= drawer["x"] + 1
    press(filters.locator("summary"))
    expect(filters).to_have_attribute("open", "")
    press(filters.locator("summary"))

    with page.expect_response(lambda reply: second in reply.url and reply.status == 200):
        press(panel.get_by_role("button", name="Next item"))
    assert parse_qs(urlsplit(page.url).fragment.partition("?")[2])["item"] == [second]
    with page.expect_response(lambda reply: first in reply.url and reply.status == 200):
        press(panel.get_by_role("button", name="Previous item"))
    assert parse_qs(urlsplit(page.url).fragment.partition("?")[2])["item"] == [first]
    # Wait for hashchange + draw() + item reply so #panel is not replaced mid-drag.
    expect(panel.get_by_role("heading", level=2)).not_to_have_text("Details")
    resize = panel.get_by_role("separator", name="Resize details")
    resize.wait_for()
    if keys:
        viewer.tab_to(page, resize, most=350)
        page.keyboard.press("ArrowLeft")
    else:
        handle = resize.bounding_box()
        assert handle
        x, y = handle["x"] + handle["width"] / 2, handle["y"] + handle["height"] / 2
        page.mouse.move(x, y)
        page.mouse.down()
        page.mouse.move(x - 40, y, steps=4)
        page.mouse.up()
    wider = panel.bounding_box()
    assert wider and wider["width"] > drawer["width"]
    page.reload()
    expect(panel).to_be_visible()
    assert panel.bounding_box() == wider

    press(panel.locator("summary", has_text="More actions"))
    expect(panel.get_by_role("button", name="Measure and bookmark")).to_have_count(0)
    press(panel.get_by_role("button", name="Copy permalink"))
    copied = page.get_by_role("textbox", name="Permalink").input_value()
    permalink = parse_qs(urlsplit(copied).fragment.partition("?")[2])
    assert permalink["item"] == [first] and permalink["rec"]
    assert "type" not in permalink, "A permalink must not depend on the current results"
    shut(page)
    with page.expect_request(lambda req: "/api/v1/register?" in req.url) as lookup:
        press(panel.get_by_role("button", name="Register lookup"))
    params = parse_qs(urlsplit(lookup.value.url).query)
    assert params["type"] == ["pocsag"] and int(params["hz"][0]) > 0
    expect(page.get_by_role("dialog", name="Register lookup")).to_contain_text(
        re.compile("register", re.IGNORECASE)
    )
    shut(page)
    press(panel.get_by_role("button", name="Correct", exact=True))
    correction = page.get_by_role("textbox", name="Corrected value")
    expect(correction).to_be_focused()
    assert correction.evaluate("node => node.tagName") == "TEXTAREA"
    page.keyboard.insert_text("Invented line one")
    page.keyboard.press("Enter")
    page.keyboard.insert_text("Invented line two")
    expect(correction).to_have_value("Invented line one\nInvented line two")
    press(page.get_by_role("button", name="Save", exact=True))
    expect(panel.locator(".corrected")).to_contain_text("Invented line two")

    # Only the first call actually plays. Sorting must not interrupt it or mark the others played.
    early, late = (where(viewer, key[f"ex-night-{name}.mp3"]) for name in ("early", "late"))
    play(page, early, late)
    reaches(page, 0.3)
    press(player(page).get_by_role("button", name="Pause", exact=True))
    volume = player(page).get_by_role("slider", name="Volume")
    viewer.tab_to(page, volume, most=350)
    page.keyboard.press("Home")
    page.keyboard.press("ArrowRight")
    assert int(volume.input_value()) > 0
    press(player(page).get_by_role("button", name="Audio controls"))
    controls = page.get_by_role("dialog", name="Audio controls")
    cutoff = controls.get_by_role("spinbutton", name="High-pass cutoff (Hz)")
    viewer.tab_to(page, cutoff)
    page.keyboard.press("ControlOrMeta+a")
    page.keyboard.insert_text("600")
    page.keyboard.press("Tab")
    expect(cutoff).to_have_value("600")
    shut(page)
    if keys:
        press(player(page).get_by_role("button", name="Queue: "))
    else:
        open_queue(page)
    before = times(page)
    press(page.get_by_role("button", name="Sort", exact=True))
    assert times(page) == before[::-1]
    expect(queue(page).last).to_have_attribute("aria-current", "true")
    press(page.get_by_role("button", name="Clear played"))
    assert times(page) == [before[1]]
    press(page.get_by_role("button", name="Save queue as collection"))
    page.keyboard.insert_text("Invented queue")
    press(page.get_by_role("button", name="Save", exact=True))
    expect(page.get_by_role("heading", name="Invented queue")).to_be_visible()

    with page.context.expect_page() as opened:
        page.evaluate("window.open(location.href, '_blank', 'noopener')")
    other = opened.value
    try:
        visit(
            other,
            viewer,
            "#/calls?tab=calls&call_visibility=all&from=2025-07-10T22:59Z&to=2025-07-10T23:01Z",
        )
        settled(other)
        row = other.locator(f"#view [data-key='{key['ex-night-early.mp3']}']")
        expect(row.get_by_text("Played", exact=True)).to_be_visible()
        unheard = other.locator(f"#view [data-key='{key['ex-night-late.mp3']}']")
        expect(unheard).to_be_visible()
        expect(unheard.get_by_text("Played", exact=True)).to_have_count(0)
    finally:
        other.close()


def check(page: Page, viewer: Viewer) -> None:
    triage(page, viewer, False)


def keyboard(page: Page, viewer: Viewer) -> None:
    triage(page, viewer, True)
