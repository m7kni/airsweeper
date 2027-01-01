"""The page of one radio or device, entered from the search, from the names and from an item."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from playwright.sync_api import Locator, Page, expect

from airsweeper import listen_search, listen_store
from tests.viewer import data
from tests.viewer.data import calls
from tools.viewer.check_calls import load
from tools.viewer.check_search import (
    ORDINARY,
    box,
    catch_up,
    count,
    everything,
    of,
    prepare,
    rows,
    settled,
    stored,
    visit,
)
from tools.viewer.run import Viewer

ORDINARY_ITEMS = data.EXPECTED["EX-101 ordinary items"]
ROUTINE_ITEMS = data.EXPECTED["EX-101 routine items"]
ALL_ITEMS = ORDINARY_ITEMS + ROUTINE_ITEMS
RADIO = "dmr-radio::EX-101"
PAGE = f"#/identity?id={RADIO}"
SUM = f"{ALL_ITEMS} items: {ORDINARY_ITEMS} ordinary and {ROUTINE_ITEMS} routine"
# Holds the requests for the numbers, or lets them fail. "asked" counts them.
HOLD = """const real = window.fetch;
window.asked = 0;
window.fetch = async (url, options = {}) => {
  if (!new URL(url, location.href).pathname.endsWith('/identities/one')) return real(url, options);
  window.asked++;
  const how = await window.numbers;
  if (how === 'fail') throw new TypeError('the network is gone');
  return real(url, options);
}"""


def total(page: Page) -> Locator:
    return page.locator(".sum")


def title(page: Page, text: str = "One radio or device") -> None:
    expect(page.get_by_role("heading", name=text, level=1)).to_be_visible()


def table(page: Page, name: str) -> dict[str, list[str]]:
    """The rows of a table by their first cell."""
    rows_ = page.get_by_role("table", name=name, exact=True).locator("tbody tr")
    texts = rows_.evaluate_all("all => all.map(r => [...r.cells].map(c => c.textContent))")
    return {first: rest for first, *rest in texts}


def three_ways_in(page: Page, viewer: Viewer) -> None:
    # From the search. The number is on two systems, and each has its own page.
    visit(page, viewer, "#/search?q=EX-101")
    settled(page)
    expect(page.get_by_role("link", name=re.compile("^All activity of EX-101"))).to_have_count(2)
    page.get_by_role("link", name="All activity of EX-101 on DMR radio").click()
    title(page)
    expect(total(page)).to_have_text(SUM)
    first = page.url
    # From an item in the list there.
    settled(page)
    rows(page).first.click()
    panel = page.get_by_role("complementary", name="Details")
    way = panel.get_by_role("link", name="All activity of EX-101 on DMR radio")
    expect(way).to_have_text("All activity")
    expect(way.locator("..")).to_have_text(f"All activity: {ALL_ITEMS} items")
    # Another identity of the item, and from an item of that page back to the first.
    panel.get_by_role("link", name="All activity of EX-TG8 on DMR talkgroup").click()
    expect(page.locator("#who")).to_have_text("EX-TG8")
    title(page, "DMR talkgroup")
    expect(page.get_by_text("dmr-group::EX-TG8", exact=True)).to_be_hidden()
    page.locator("#who").locator("..").get_by_text("Technical detail", exact=True).click()
    expect(page.get_by_text("dmr-group::EX-TG8", exact=True)).to_be_visible()
    wanted = len(stored(viewer, of("EX-TG8", "dmr-group")))
    expect(total(page)).to_contain_text(f"{wanted} items")
    settled(page)
    everything(page)
    key = stored(viewer, f"{ORDINARY} AND {of('EX-101', 'dmr-radio')}")[0]
    page.locator(f"#view [data-key='{key}'] [data-open]").click()
    way.click()
    expect(page.locator("#who")).to_have_text("EX-101")
    expect(total(page)).to_have_text(SUM)
    assert page.url == first, "an item leads to another address than the search"
    # From the names.
    visit(page, viewer, "#/identity?tab=named")
    expect(page.get_by_text("No names yet")).to_be_visible()
    viewer.pg.execute(  # the server of these checks has no way to edit
        "INSERT INTO viewer.edit(kind,subject,source,value) VALUES('name',%s,'owner','\"Bus depot\"')",
        (RADIO,),
    )
    page.reload()
    page.get_by_role("table", name="Names").wait_for()
    names = table(page, "Names")
    assert names["Bus depot (EX-101)"][:2] == ["DMR radio", str(ALL_ITEMS)]
    page.get_by_role("link", name="Bus depot (EX-101)").click()
    expect(total(page)).to_have_text(SUM)
    assert page.url == first
    expect(page.locator(".numbers dl")).to_contain_text("Bus depot")


def what_it_says(page: Page, viewer: Viewer) -> None:
    visit(page, viewer, PAGE)
    expect(total(page)).to_have_text(SUM)
    # Routine frames stay folded, and their number shows.
    settled(page)
    expect(count(page)).to_have_text(f"{ORDINARY_ITEMS} items")
    expect(page.locator(".hidden-count")).to_contain_text(f"{ROUTINE_ITEMS} routine frames hidden")
    assert everything(page) == stored(viewer, f"{ORDINARY} AND {of('EX-101', 'dmr-radio')}")
    card = page.locator("#view .card").first
    for text in ("DMR radio", "Not known", RADIO):
        expect(card).to_contain_text(text)
    did = {name: cells[:2] for name, cells in table(page, "What it did").items()}
    assert did == {
        "Routine frames": ["26", "26"], "Registrations": ["26", "26"], "Calls": ["5", "5"],
        "Messages": ["3", "3"], "Texts": ["3", "3"], "All": [str(ALL_ITEMS)] * 2,
    }  # fmt: skip
    # Whom it was heard with, and the way to those items.
    [(who, [system, together, *others])] = table(page, "Heard with").items()
    assert (who, system, together) == ("EX-TG8", "DMR talkgroup", f"{ALL_ITEMS} items")
    assert len(others) == 3 and all(others)
    page.get_by_role("link", name="34 items with EX-TG8 on DMR talkgroup").click()
    title(page, "Search")
    settled(page)
    expect(count(page)).to_have_text(f"{ALL_ITEMS} items")
    page.go_back()
    # The same number elsewhere is another page with its own total.
    page.locator(".same").get_by_role("link", name="EX-101 on NXDN radio").click()
    expect(total(page)).to_have_text("1 item: 1 ordinary and 0 routine")
    # A kind narrows the list. The numbers of the page stay.
    page.go_back()
    page.get_by_role("button", name="List only: Routine frames").click()
    expect(count(page)).to_have_text(f"{ROUTINE_ITEMS} items")
    expect(total(page)).to_have_text(SUM)
    page.get_by_role("button", name="Clear all").click()
    expect(count(page)).to_have_text(f"{ORDINARY_ITEMS} items")
    # Positions, status and the like have rows of their own.
    visit(page, viewer, "#/identity?id=callsign::EX-120")
    wanted = len(stored(viewer, of("EX-120", "callsign")))
    expect(total(page)).to_contain_text(f"{wanted} items")
    did = table(page, "What it did")
    assert sum(int(did[name][0]) for name in did if "osition" in name) == wanted


def tunings(page: Page, viewer: Viewer) -> None:
    """Explain why two calls have six records and make the other tunings reachable."""
    load(viewer, calls.tuned())
    catch_up(viewer)
    visit(page, viewer, "#/identity?id=dmr-group::EX-TG-Tuned")
    expect(total(page)).to_contain_text("6 items")
    expect(count(page)).to_have_text("2 items")
    page.get_by_text("Why can the counts differ?", exact=True).press("Enter")
    expect(page.get_by_text("one row per transmission", exact=False)).to_be_visible()
    rows(page).first.click()
    expect(page.locator("#panel")).to_contain_text("3 tunings in 1 recording")


def dates(page: Page, viewer: Viewer) -> None:
    def numbers() -> list[Any]:
        settled(page)
        # The list can finish before the separate count of hidden routine frames.
        expect(page.locator(".hidden-count")).to_have_attribute("data-state", "exact")
        expect(total(page)).to_be_visible()
        expect(page.locator(".numbers")).not_to_have_attribute("aria-busy", "true")
        return [
            total(page).text_content(), page.locator(".numbers dl").text_content(),
            table(page, "What it did"), table(page, "Heard with"),
            count(page).text_content(), page.locator(".hidden-count").text_content(),
        ]  # fmt: skip

    visit(page, viewer, PAGE)
    before = numbers()
    times: list[datetime] = [t for (t,) in viewer.pg.execute(
        f"SELECT e.t FROM event e WHERE {of('EX-101', 'dmr-radio')} ORDER BY 1".encode())]  # fmt: skip
    start, end = (t.isoformat().replace("+00:00", "Z") for t in (times[3], times[-5]))
    page.get_by_role("button", name="Choose a time range").click()
    dialog = page.get_by_role("dialog", name="Choose a time range")
    dialog.get_by_label("From").fill("2025-10-26T00:00")
    dialog.get_by_label("Before").fill("2025-10-26T00:05")
    dialog.get_by_role("button", name="Search").click()
    expect(page).to_have_url(re.compile("from=.*to="))
    visit(page, viewer, f"{PAGE}&from={start}&to={end}")
    after = numbers()
    ranged = f"{of('EX-101', 'dmr-radio')} AND e.t>=%s AND e.t<%s"
    items = len(stored(viewer, ranged, start, end))
    listed = len(stored(viewer, f"{ORDINARY} AND {ranged}", start, end))
    assert items == ALL_ITEMS - 8 and 0 < listed < ORDINARY_ITEMS
    assert (
        after[0]
        == f"{items} items: {listed} ordinary and {items - listed} routine in the chosen time"
    )
    assert after[2]["All"][0] == str(items) and after[3]["EX-TG8"][1] == f"{items} items"
    assert after[4] == f"{listed} items"
    same = [i for i, (a, b) in enumerate(zip(before, after, strict=True)) if a == b]
    assert not same, f"the dates changed nothing in {same}"
    # The dates go along to the other page, and All times brings every number back.
    page.get_by_role("link", name="EX-TG8", exact=True).click()
    expect(total(page)).to_contain_text("in the chosen time")
    # A refresh may return the same tallies in another order. Move the frame
    # rows without changing any of the counts before revisiting the page.
    viewer.pg.execute("UPDATE viewer_derived.met_hour SET events=events WHERE kind='frame'")
    page.go_back()
    page.get_by_role("button", name="All times").click()
    expect(total(page)).to_have_text(SUM)
    assert numbers() == before, "All times changed the identity breakdown"
    page.get_by_role("button", name="Last 24 hours").click()
    expect(total(page)).to_have_text("0 items in the chosen time")


def left_and_back(page: Page, viewer: Viewer) -> None:
    """The numbers survive leaving, whether their answer comes while away, later or never."""
    for how, first in (("go", True), ("go", False), ("fail", True)):
        visit(page, viewer, "#/home")
        title(page, "Home")
        page.evaluate("() => { window.numbers = new Promise((go) => { window.letGo = go; }); }")
        page.evaluate(f"location.hash = '{PAGE}'")
        settled(page)
        expect(page.locator(".numbers")).to_have_attribute("aria-busy", "true")
        page.evaluate("location.hash = '#/search'")
        title(page, "Search")
        if first:
            page.evaluate(f"window.letGo('{how}')")
            page.wait_for_timeout(200)
        page.go_back()
        title(page)
        if not first:
            page.evaluate(f"window.letGo('{how}')")
        if how == "fail":
            expect(page.locator(".numbers")).to_contain_text("The numbers did not load")
            page.evaluate("window.numbers = undefined")
            page.get_by_role("button", name="Count again").click()
        expect(total(page)).to_have_text(SUM)
        expect(page.locator(".numbers")).not_to_have_attribute("aria-busy", "true")
        settled(page)
    # A dialog does not stay open over another screen.
    page.get_by_role("button", name="Choose a time range").click()
    page.go_back()
    expect(page.get_by_role("dialog")).to_have_count(0)


def one_marker(page: Page, viewer: Viewer) -> None:
    """Items that arrive between the numbers and the list are in both or in neither."""
    visit(page, viewer, "#/home")
    title(page, "Home")
    page.evaluate("() => { window.numbers = new Promise((go) => { window.letGo = go; }); }")
    page.evaluate(f"location.hash = '{PAGE}'")
    settled(page)
    arrive_radio(viewer, "late-one")
    # The numbers are counted after this arrival, and the list was made before it.
    page.evaluate("window.letGo()")
    expect(total(page)).to_have_text(SUM)
    assert page.evaluate("window.asked") == 2, "the numbers did not follow the list"
    expect(count(page)).to_contain_text(f"{ORDINARY_ITEMS} items")
    page.locator(".news").get_by_role("button").click(timeout=45_000)
    more = f"{ALL_ITEMS + 1} items: {ORDINARY_ITEMS + 1} ordinary and {ROUTINE_ITEMS} routine"
    expect(total(page)).to_have_text(more)
    # The search finds a new recording only when the worker has read it, and the list says so.
    settled(page, "stale")
    expect(count(page)).to_contain_text("More may appear")
    catch_up(viewer)
    page.reload()
    expect(total(page)).to_have_text(more)
    expect(count(page)).to_have_text(f"{ORDINARY_ITEMS + 1} items")


def arrive_radio(viewer: Viewer, name: str) -> None:
    """Load one more call of the radio, in a new recording."""
    made = data.Recording(
        name, "EX-Receiver-3", datetime(2025, 10, 26, 6, tzinfo=UTC), data.TRUNKED
    )
    made.add("calls", "dmr", 5, source="EX-101", talkgroup="EX-TG8", seconds=3, status="ok")
    with TemporaryDirectory() as folder:
        path = Path(folder) / f"{name}.db"
        with listen_store.run(path, {}) as (db, run):
            listen_store.insert(db, run, data.AUDIO, made.rows, made.source)
        listen_search.sync(viewer.pg, path)
    viewer.pg.execute("SET search_path=radio,public")


def odd_addresses(page: Page, viewer: Viewer) -> None:
    visit(page, viewer, "#/identity?id=EX-101")
    page.get_by_role("table", name="Systems with this number").wait_for()
    assert page.get_by_role("table").locator("tbody a").count() == 2
    visit(page, viewer, "#/identity?id=EX-none")
    expect(page.get_by_text("Nothing with this number")).to_be_visible()
    visit(page, viewer, "#/identity?id=dmr-radio::EX-none")
    expect(total(page)).to_have_text("0 items")
    for bad in ("a:b", "dmr-radio::%25E0%25A4", f"{RADIO}&id=nxdn-radio::EX-101"):
        visit(page, viewer, f"#/identity?id={bad}")
        expect(page.get_by_text("This address names no single identity")).to_be_visible()


def narrow(page: Page, viewer: Viewer) -> None:
    for width in (1440, 1000, 800, 600):
        page.set_viewport_size({"width": width, "height": 900})
        visit(page, viewer, PAGE)
        expect(total(page)).to_have_text(SUM)
        settled(page)
        for name in ("Choose a time range", "Last 7 days", "List only: Calls"):
            page.get_by_role("button", name=name).click(trial=True)
        wide = page.evaluate("document.documentElement.scrollWidth - innerWidth")
        assert wide <= 0, f"at {width} px the page is {wide} px too wide"
    page.set_viewport_size({"width": 1440, "height": 900})


def check(page: Page, viewer: Viewer) -> None:
    prepare(viewer)
    page.add_init_script(HOLD)
    for part in (
        three_ways_in, what_it_says, dates, left_and_back, odd_addresses, narrow, one_marker, tunings,
    ):  # fmt: skip
        try:
            part(page, viewer)
        except Exception as error:
            error.add_note(f"in {part.__name__}")
            raise


def keyboard(page: Page, viewer: Viewer) -> None:
    prepare(viewer)
    page.goto(viewer.url)
    title(page, "Home")
    page.keyboard.press("g")
    page.keyboard.press("s")
    title(page, "Search")
    page.keyboard.press("/")
    expect(box(page)).to_be_focused()
    page.keyboard.type(RADIO)
    page.keyboard.press("Enter")
    link = page.get_by_role("link", name="All activity of EX-101 on DMR radio")
    expect(link).to_be_visible()
    settled(page)
    viewer.tab_to(page, link)
    page.keyboard.press("Enter")
    title(page)
    expect(total(page)).to_have_text(SUM)
    settled(page)
    viewer.tab_to(page, page.get_by_role("button", name="Choose a time range"))
    page.keyboard.press("Enter")
    expect(page.get_by_role("dialog")).to_be_visible()
    page.keyboard.press("Escape")
    calls = page.get_by_role("button", name="List only: Calls")
    viewer.tab_to(page, calls)
    page.keyboard.press("Enter")
    expect(count(page)).to_have_text("5 items")
    viewer.tab_to(page, page.get_by_role("link", name="EX-TG8", exact=True))
    page.keyboard.press("Enter")
    expect(page.locator("#who")).to_have_text("EX-TG8")
