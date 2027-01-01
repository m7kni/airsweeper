"""Drive the Calls filters and their saved scopes through the real viewer."""

import re
from urllib.parse import urlencode

from playwright.sync_api import Page, expect

from tests.viewer import data
from tests.viewer.data import calls
from tools.viewer.check_calls import keys, load
from tools.viewer.check_edits import activate
from tools.viewer.check_search import count, prepare, rows, settled, shown, visit
from tools.viewer.run import Viewer

EDITS = True
CHANNEL = 452_123_451
PAGE_CHANNEL = CHANNEL + 100_000
PAGE_SIZE = 50
PAGE_CALLS = 53
MODES = {
    "marine-fm": "Marine FM",
    "airband-am": "Airband AM",
    "nxdn96": "NXDN 9600",
    "nxdn48": "NXDN 4800",
    "short-fm": "Short FM",
}


def exercise(page: Page, viewer: Viewer, *, keyboard_only: bool) -> None:
    made = data.Recording("call-controls", "EX-Receiver-1", calls.SIX, CHANNEL)
    for i, mode in enumerate(MODES):
        made.add("calls", mode, 60 * i, file=f"ex-mode-{i}.mp3", status="audio", seconds=8)
    made.add(
        "calls", "marine-fm", 600, frequency_hz=CHANNEL + 1,
        file="ex-next-hertz.mp3", status="audio", seconds=8,
    )  # fmt: skip
    # Isolate the pager from the demo and from grouped copies. Every call should be visible.
    paging = data.Recording("call-control-pages", "EX-Receiver-1", calls.SIX, PAGE_CHANNEL)
    for i in range(PAGE_CALLS):
        paging.add("calls", "dmr", i * 20, file=f"ex-page-{i}.mp3", status="audio", seconds=8)
    load(viewer, *calls.recordings(), made, paging)
    prepare(viewer)
    by_file = keys(viewer)
    press = activate(page, viewer, keyboard_only)
    side = page.get_by_role("group", name="Filters", exact=True)
    slot = side.get_by_role("combobox", name="Slot", exact=True)
    colour = side.get_by_role("combobox", name="Colour code", exact=True)
    switch = page.get_by_role("group", name="What to list")

    def action(name: str):
        return page.get_by_role("button", name=name, exact=True)

    def return_to_search() -> None:
        if keyboard_only:
            page.keyboard.press("/")
            expect(
                page.get_by_role("combobox", name="Search the calls", exact=True)
            ).to_be_focused()

    def channel(value: str) -> None:
        control = side.get_by_role("combobox", name="Single channel")
        expect(control).to_be_enabled()
        choices = control.locator("option").evaluate_all("all => all.map(one => one.value)")
        assert value in choices
        if keyboard_only:
            viewer.tab_to(page, control)
            # This is the first recorded Marine FM frequency, below the neighbouring hertz.
            page.keyboard.press("ArrowDown")
        else:
            control.select_option(value)
        expect(control).to_have_value(value)
        expect(count(page)).to_have_text("1 item")

    visit(page, viewer, "#/calls?tab=calls&type=marine-fm&field.slot=1&field.colour=3")
    settled(page)
    # Old bookmarks keep doing what they asked. The filter chips can still remove the fields.
    assert not slot.is_visible(), "Slot is visible for a non-DMR call type"
    expect(colour).to_be_hidden()
    expect(count(page)).to_have_text("0 items")
    press(page.get_by_role("button", name="Remove the filter slot: 1"))
    press(page.get_by_role("button", name="Remove the filter colour: 3"))
    expect(count(page)).to_have_text("2 items")
    # An address with no type, or an explicit DMR type, offers both controls.
    press(page.get_by_role("checkbox", name="Marine FM", exact=True))
    expect(page).to_have_url(f"{viewer.url}#/calls?tab=calls")
    expect(slot).to_be_visible()
    expect(colour).to_be_visible()
    return_to_search()  # DMR is above Marine FM; do not Tab around the long results list.
    dmr = side.get_by_role("checkbox", name="DMR", exact=True)
    press(dmr)
    expect(page).to_have_url(f"{viewer.url}#/calls?type=dmr&tab=calls")
    expect(dmr).to_be_checked()
    expect(slot).to_be_visible()
    expect(colour).to_be_visible()

    visit(page, viewer, f"#/calls?tab=calls&type=dmr&freq={PAGE_CHANNEL}")
    expect(count(page)).to_have_text(f"{PAGE_CALLS} items")
    settled(page)
    wanted = [by_file[f"ex-page-{i}.mp3"] for i in reversed(range(PAGE_CALLS))]
    entries = rows(page)
    expect(entries).to_have_count(PAGE_SIZE)
    assert shown(page) == wanted[:PAGE_SIZE]
    more = action("Show more")
    if keyboard_only:
        # Move between calls without tabbing through every checkbox and play button.
        viewer.tab_to(page, entries.first)
        for _ in range(PAGE_SIZE - 1):
            page.keyboard.press("j")
        expect(entries.last).to_be_focused()
        viewer.tab_to(page, more, most=3)
    press(more)
    expect(entries).to_have_count(PAGE_CALLS)
    expect(page.get_by_text(re.compile(r"^That is everything"))).to_be_visible()
    assert shown(page) == wanted
    if keyboard_only:
        expect(entries.nth(PAGE_SIZE)).to_be_focused()
    return_to_search()
    expect(action("Follow")).to_be_visible()
    press(action(f"Tag {PAGE_CALLS} items"))
    expect(page.get_by_role("dialog")).to_be_visible()
    page.keyboard.press("Escape")
    expect(page.get_by_role("dialog")).to_have_count(0)
    expect(action(f"Tag {PAGE_CALLS} items")).to_be_focused()
    return_to_search()
    press(page.get_by_role("checkbox", name=f"Select all {PAGE_CALLS} shown"))
    expect(action("Add selected to collection")).to_be_visible()

    visit(page, viewer, "#/calls?tab=calls&type=marine-fm")
    expect(count(page)).to_have_text("2 items")
    for name in MODES.values():
        expect(page.get_by_role("checkbox", name=name, exact=True)).to_be_visible()
    expect(page.get_by_role("region", name="Results")).to_contain_text("Marine FM")
    channel(str(CHANNEL))
    assert shown(page) == [by_file["ex-mode-0.mp3"]]
    expect(page).to_have_url(f"{viewer.url}#/calls?type=marine-fm&freq={CHANNEL}&tab=calls")
    press(switch.get_by_role("button", name="Conversations"))
    expect(count(page)).to_have_text("1 conversation")
    expect(colour).to_be_hidden()
    order = page.get_by_role("combobox", name="Sort by")
    if keyboard_only:
        viewer.tab_to(page, order)
        page.keyboard.press("End")
    else:
        order.select_option("most_calls")
    expect(page).to_have_url(re.compile(r"[?&]sort=most_calls$"))
    expect(order).to_have_value("most_calls")
    expect(count(page)).to_have_text("1 conversation")
    expect(page.get_by_role("region", name="Results")).to_contain_text("Marine FM")

    def save(name: str) -> None:
        expect(action("Save search")).to_be_enabled()
        press(action("Save search"))
        dialog = page.get_by_role("dialog", name="Save this search")
        expect(dialog.get_by_role("textbox", name="Name")).to_be_focused()
        page.keyboard.insert_text(name)
        page.keyboard.press("Enter")
        expect(dialog).to_have_count(0)
        expect(page.locator("#toast")).to_contain_text("Search saved.")

    def reopen(name: str, total: str) -> None:
        press(page.get_by_role("link", name="Tags and rules", exact=True).first)
        press(page.get_by_role("link", name="Saved searches", exact=True))
        press(page.get_by_role("link", name=name, exact=True))
        expect(page.get_by_role("heading", level=1, name="Search", exact=True)).to_be_visible()
        expect(count(page)).to_have_text(total)

    def alert(name: str, total: str) -> dict:
        expect(action("Create alert")).to_be_enabled()
        press(action("Create alert"))
        title = page.get_by_role("textbox", name="Alert name")
        if keyboard_only:
            viewer.tab_to(page, title)
            page.keyboard.insert_text(name)
        else:
            title.fill(name)
        press(action("Preview"))
        expect(page.get_by_role("heading", name=f"Past matches · {total}")).to_be_visible()
        press(action("Save alert"))
        expect(page.get_by_role("heading", name=name, exact=True)).to_be_visible()
        reply = page.request.get(f"{viewer.url}api/v1/alerts")
        assert reply.ok
        return next(one["filter"] for one in reply.json()["alerts"] if one["name"] == name)

    expect(action("Save search")).to_be_enabled()
    press(action("Save search"))
    expect(page.get_by_role("dialog", name="Save this search")).to_be_visible()
    page.keyboard.press("Escape")
    expect(action("Save search")).to_be_focused()
    save("One invented channel")
    before = page.url
    assert alert("One channel alert", "1 transmission") == {
        "types": ["marine-fm"], "frequencies": [{"hz": CHANNEL, "tolerance": 0}],
        "kinds": ["call"], "call_visibility": "visible",
    }  # fmt: skip
    page.go_back()
    expect(page).to_have_url(before)
    expect(order).to_have_value("most_calls")
    reopen("One invented channel", "1 item")
    assert shown(page) == [by_file["ex-mode-0.mp3"]]
    assert "sort=most_calls" not in page.url

    # A typed boolean expression, exclusion and geographic condition are not flattened.
    q = "(type:marine-fm OR type:nxdn96) -tag:example-hidden bbox:-2,-1,2,1"
    visit(page, viewer, "#/calls?" + urlencode({"tab": "calls", "q": q, "call_visibility": "all"}))
    settled(page)
    expect(slot).to_be_hidden()
    save("Invented area scope")
    assert alert("Area alert", "0 transmissions") == {
        "kinds": ["call"], "call_visibility": "all", "exclude_tags": ["example-hidden"],
        "bbox": [-2, -1, 2, 1], "any_of": [{"types": ["marine-fm"]}, {"types": ["nxdn96"]}],
    }  # fmt: skip
    reopen("Invented area scope", "0 items")
    assert q in page.get_by_role("combobox", name="Search", exact=True).input_value()

    visit(page, viewer, f"#/calls?tab=calls&type=marine-fm&freq={CHANNEL}~1")
    expect(count(page)).to_have_text("2 items")
    visit(page, viewer, f"#/calls?tab=calls&type=marine-fm&freq={CHANNEL}..{CHANNEL + 1}")
    expect(count(page)).to_have_text("1 item")
    assert shown(page) == [by_file["ex-mode-0.mp3"]]
    visit(page, viewer, "#/calls?q=on:2025-07-10")
    settled(page)
    expect(action("Save search")).to_be_disabled()
    expect(action("Create alert")).to_be_enabled()
    expect(page.get_by_role("status").filter(has_text="time filter")).to_be_visible()
    visit(page, viewer, "#/calls?during=lantern")
    settled(page)
    expect(action("Save search")).to_be_disabled()
    expect(action("Create alert")).to_be_disabled()
    expect(page.get_by_role("status").filter(has_text="words during calls")).to_be_visible()


def check(page: Page, viewer: Viewer) -> None:
    exercise(page, viewer, keyboard_only=False)


def keyboard(page: Page, viewer: Viewer) -> None:
    exercise(page, viewer, keyboard_only=True)
