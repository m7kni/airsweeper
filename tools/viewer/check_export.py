"""Exporting a search result, against the real service, worker and database."""

from __future__ import annotations

import csv
import json
import re
from typing import Any

from playwright.sync_api import Download, Locator, Page, expect

from tools.viewer.check_player import until
from tools.viewer.check_search import arrive, catch_up, prepare, rows, settled, stored, visit
from tools.viewer.run import Viewer

EDITS = True
MANY = 12_000  # the page stops counting at 10,000
EVERY = "Export every match"
FAILED = "p.name='pocsag' AND e.checked='failed'"
BROKEN = (  # the storage of the browser is off, and is full
    """Object.defineProperty(window, "localStorage", {
        get() { throw new DOMException("invented", "SecurityError"); } })""",
    """Storage.prototype.setItem = () => {
        throw new DOMException("invented", "QuotaExceededError"); }""",
)


def read(download: Download) -> list[dict[str, Any]]:
    assert re.fullmatch(
        r"airsweeper-\d+-items?-\d{8}T\d{6}Z\.(csv|json)", download.suggested_filename
    )
    text = download.path().read_text()
    if download.suggested_filename.endswith(".json"):
        return json.loads(text)["items"]
    return list(csv.DictReader(text.splitlines()))


def keys(download: Download) -> list[str]:
    return [row["key"] for row in read(download)]


def ask(page: Page, button: str, format_: str, matches: int = MANY) -> None:
    page.get_by_role("button", name=button, exact=True).click()
    dialog = page.get_by_role("dialog", name=button)
    dialog.get_by_label("Format").select_option(format_)
    dialog.get_by_role("button", name="Export", exact=True).click()
    if button == EVERY:  # the exact number is only known now
        said = f"There are {matches:,} matches. Press Export again to export them."
        expect(dialog.get_by_role("alert")).to_have_text(said, timeout=15_000)
        dialog.get_by_role("button", name="Export", exact=True).click()
    expect(dialog).to_have_count(0)


def card(page: Page, text: str = "") -> Locator:
    return page.locator("#exports article").filter(has_text=text)


def fetch(page: Page, button: str, format_: str, matches: int = MANY) -> Download:
    """Export, and get the file that the page downloads by itself when it is done."""
    with page.expect_download(timeout=20_000) as waiting:
        ask(page, button, format_, matches)
    return waiting.value


def many(viewer: Viewer) -> None:
    """Enough items to look at an export while it is written, and a pause in each of its steps."""
    viewer.pg.execute(
        """CREATE FUNCTION public.slowly() RETURNS trigger LANGUAGE plpgsql AS
            $$ BEGIN PERFORM pg_sleep(0.4); RETURN new; END $$;
        CREATE TRIGGER slowly BEFORE UPDATE OF progress ON viewer.job
            FOR EACH ROW EXECUTE FUNCTION public.slowly()"""
    )
    viewer.pg.execute(
        """INSERT INTO event(t,sample_start,freq_hz,uid,event_key_bytes,recording_id,protocol_id,
            decoder_id,kind,checked,fields)
        SELECT t-n*interval '1 second',n,200000000,left(k,32)::uuid,decode(k,'hex'),recording_id,protocol_id,
            decoder_id,kind,checked,'{"words":"invented"}'
        FROM (SELECT * FROM event WHERE kind='message' ORDER BY id LIMIT 1) e
        CROSS JOIN LATERAL (SELECT n,md5('a'||n)||md5('b'||n) AS k FROM generate_series(1,%s) n) x""",
        (MANY,),
    )
    viewer.pg.execute("ANALYZE event")
    catch_up(viewer)
    viewer.pg.execute("SET search_path=radio,public")


def check(page: Page, viewer: Viewer) -> None:
    prepare(viewer)
    visit(page, viewer, "#/search?type=pocsag&check=failed")
    settled(page)
    wanted = stored(viewer, FAILED)
    assert len(wanted) == 15
    # Items that arrive after the list are in neither the number nor the file.
    arrive(viewer, "arrived", "invented and late")
    catch_up(viewer)
    # A late stylesheet can put the first card in the page grid for one layout.
    # Measure on insertion, not just once the download has finished.
    width = page.evaluate("""() => {
        const bar = document.querySelector("#view .rbar");
        const observer = new MutationObserver(() => {
            if (!document.querySelector("#exports")) return;
            window.firstExportWidth = bar.offsetWidth;
            observer.disconnect();
        });
        observer.observe(document.body, {childList: true});
        return bar.offsetWidth;
    }""")
    file = fetch(page, "Export 15 matches", "json")
    assert page.evaluate("window.firstExportWidth") == width > 0, "first export resized results"
    assert keys(file) == wanted
    link = read(file)[0]["links"]["item"]
    assert link.startswith(viewer.url)

    # Chosen items. The card of the first export stays until it is dismissed.
    for place in (0, 2, 3, 5, 8):
        page.locator("#view .pick input").nth(place).check()
    assert keys(fetch(page, "Export 5 selected", "csv")) == [wanted[i] for i in (0, 2, 3, 5, 8)]
    expect(card(page)).to_have_count(2)
    expect(card(page, "The file has 5 rows")).to_have_count(1)
    with page.expect_download() as again:
        card(page, "15 items").get_by_role("button", name="Download").click()
    assert keys(again.value) == wanted
    for text in ("15 items", "5 items as CSV"):
        card(page, text).get_by_role("button", name="Dismiss").click()
    expect(page.locator("#exports")).to_have_count(0)

    # The link in a row leads to the item.
    visit(page, viewer, link.removeprefix(viewer.url))
    settled(page)
    expect(page.locator(f'#view .rows [data-key="{wanted[0]}"]')).to_have_count(1)
    calls(page, viewer)
    redacted(page, viewer)
    interrupted(page, viewer)
    for broken in BROKEN:
        unsaved(page, viewer, broken)
    failure(page, viewer)
    narrow(page, viewer)


def calls(page: Page, viewer: Viewer) -> None:
    """From a list of conversations the file has their calls, one row each, without the copies."""
    copies = "SELECT call FROM conversation_members WHERE copy_of IS NOT NULL"
    wanted = stored(viewer, f"e.kind='call' AND e.id NOT IN ({copies})")
    visit(page, viewer, "#/calls")
    settled(page)
    assert sorted(keys(fetch(page, EVERY, "json", len(wanted)))) == sorted(wanted)
    card(page).get_by_role("button", name="Dismiss").click()
    expect(page.locator("#exports")).to_have_count(0)


def redacted_row(format_: str, row: dict[str, Any], original: dict[str, Any]) -> None:
    """The changed row keeps its key and metadata but loses every piece of content."""
    if format_ == "json":
        assert row["encrypted"] is True
        assert row["texts"] == {} and row["transcripts"] == {}
        assert row["raw_hex"] is None
        assert row["links"]["audio"] is None and row["links"]["clips"] is None
        text, raw = original["texts"]["message"], original["raw_hex"]
    else:
        assert row["encrypted"] == "true"
        assert not any(value for name, value in row.items() if name.startswith("texts."))
        assert not any(value for name, value in row.items() if name.startswith("transcripts."))
        assert not row.get("raw_hex")
        assert not row.get("links.audio") and not row.get("links.clips")
        text, raw = original["texts.message"], original["raw_hex"]
    assert text and raw
    written = json.dumps(row)
    assert text not in written and raw not in written


def redacted(page: Page, viewer: Viewer) -> None:
    """A download redacts a row that turns out encrypted, keeps the rest and a new export works."""
    visit(page, viewer, "#/search?type=pocsag&check=failed")
    settled(page)
    wanted = stored(viewer, FAILED)
    assert len(wanted) == 15
    key = wanted[4]
    # Give the row bytes that the download must remove, even if the fixture has none.
    viewer.pg.execute("UPDATE event SET raw=decode('5ec2e7','hex') WHERE event_key=%s", (key,))
    original = {
        format_: read(fetch(page, "Export 15 matches", format_)) for format_ in ("json", "csv")
    }
    expect(card(page)).to_have_count(2)
    for before in original.values():
        assert [row["key"] for row in before] == wanted
    target = original["json"][4]
    assert target["texts"] and target["raw_hex"] == "5ec2e7"
    assert target["links"]["clips"]
    assert original["csv"][4]["texts.message"] and original["csv"][4]["raw_hex"] == "5ec2e7"

    viewer.pg.execute("UPDATE event SET encrypted=true WHERE event_key=%s", (key,))
    for format_, before in original.items():
        one = card(page, f"15 items as {format_.upper()}")
        with page.expect_download(timeout=20_000) as waiting:
            one.get_by_role("button", name="Download").click()
        after = read(waiting.value)
        assert [row["key"] for row in after] == wanted
        redacted_row(format_, after[4], before[4])
        assert all(after[i] == before[i] for i in range(len(wanted)) if i != 4)
        expect(one.get_by_role("status")).to_contain_text(
            "The file has 15 rows. It is kept for a day."
        )
        expect(one.get_by_role("button", name="Download")).to_be_enabled()

    again = read(fetch(page, "Export 15 matches", "json"))
    assert [row["key"] for row in again] == wanted
    redacted_row("json", again[4], original["json"][4])
    assert all(again[i] == original["json"][i] for i in range(len(wanted)) if i != 4)
    while card(page).count():
        card(page).first.get_by_role("button", name="Dismiss").click()
    expect(page.locator("#exports")).to_have_count(0)


def interrupted(page: Page, viewer: Viewer) -> None:
    """Leave the screen and load the page again during an export, then cancel it."""
    many(viewer)
    visit(page, viewer, "#/search?freq=200000000")
    settled(page, "at least")
    ask(page, EVERY, "csv")
    one = card(page, f"{MANY:,} items as CSV")
    expect(one.get_by_text("It is being written.")).to_be_visible(timeout=15_000)
    page.get_by_role("link", name="Home", exact=True).first.click()
    expect(page.get_by_role("heading", level=1)).to_be_focused()
    expect(one).to_be_visible()
    page.reload()
    expect(one.get_by_role("progressbar")).to_be_visible()
    before = float(one.get_by_role("progressbar").get_attribute("value") or 0)
    until(
        page,
        "(before) => document.querySelector('#exports progress').value > before",
        arg=before,
    )
    one.get_by_role("button", name="Cancel").click()
    said = one.get_by_text(
        re.compile(r"The export was stopped\. [\d,]+ of 12,000 rows were written")
    )
    expect(said).to_be_visible(timeout=15_000)
    expect(one.get_by_role("button", name="Download")).to_have_count(0)
    one.get_by_role("button", name="Dismiss").click()


def unsaved(page: Page, viewer: Viewer, broken: str) -> None:
    """A tab that cannot save anything still shows its exports, whatever another tab does."""
    tab = page.context.new_page()
    tab.add_init_script(broken)
    visit(tab, viewer, "#/search?freq=200000000")
    settled(tab, "at least")
    ask(tab, EVERY, "csv")
    one = card(tab, f"{MANY:,} items as CSV")
    expect(one.get_by_text("It is being written.")).to_be_visible(timeout=15_000)
    expect(one.get_by_role("progressbar")).to_be_visible()

    # What a tab that can save starts, dismisses and clears leaves the card of this one alone.
    visit(page, viewer, "#/search?type=pocsag&check=failed")
    settled(page)
    with page.expect_download(timeout=30_000) as waiting:
        ask(page, "Export 15 matches", "json")
        if "setItem" in broken:  # it can still read, so it hears of the other one
            expect(card(tab, "15 items as JSON")).to_have_count(1)
        expect(one).to_have_count(1)
        one.get_by_role("button", name="Cancel").click()
        expect(one.get_by_text("The export was stopped")).to_be_visible(timeout=15_000)
    assert keys(waiting.value) == stored(viewer, FAILED)
    card(page).get_by_role("button", name="Dismiss").click()
    expect(card(tab, "15 items as JSON")).to_have_count(0)
    page.evaluate("localStorage.setItem('invented', '1'); localStorage.clear()")
    expect(one).to_have_count(1)
    one.get_by_role("button", name="Dismiss").click()
    expect(card(tab)).to_have_count(0)

    # A small one gives its file, and a dismissed one does not come back with the next.
    visit(tab, viewer, "#/search?type=pocsag&check=failed")
    settled(tab)
    for format_ in ("csv", "json"):
        assert keys(fetch(tab, "Export 15 matches", format_)) == stored(viewer, FAILED)
        expect(card(tab)).to_have_count(1)
        card(tab).get_by_role("button", name="Dismiss").click()
        expect(card(tab)).to_have_count(0)
    tab.close()


def failure(page: Page, viewer: Viewer) -> None:
    visit(page, viewer, "#/search?freq=200000000")
    settled(page, "at least")
    ask(page, EVERY, "json")
    one = card(page, f"{MANY:,} items as JSON")
    viewer.pg.execute("DELETE FROM viewer.selection_item WHERE place>11500")
    expect(
        one.get_by_text(
            re.compile(
                "The export failed.* 11,500 of 12,000 rows were written, and there is no file"
            )
        )
    ).to_be_visible(timeout=60_000)
    expect(one.get_by_role("button", name="Download")).to_have_count(0)
    page.reload()
    expect(one.get_by_text("The export failed")).to_be_visible()


def narrow(page: Page, viewer: Viewer) -> None:
    """The button and the card can be reached at every width of the window."""
    for width in (1180, 900, 700):
        page.set_viewport_size({"width": width, "height": 900})
        visit(page, viewer, "#/search?type=pocsag&check=failed")
        settled(page)
        expect(page.get_by_role("button", name="Export 15 matches")).to_be_in_viewport()
        place = card(page).first.bounding_box()
        assert place and place["x"] >= 0 and place["x"] + place["width"] <= width
        last = page.locator("#view .foot")
        last.scroll_into_view_if_needed()
        page.evaluate("scrollTo(0, document.body.scrollHeight)")
        foot, cards = last.bounding_box(), page.locator("#exports").bounding_box()
        assert foot and cards and foot["y"] + foot["height"] <= cards["y"], (width, foot, cards)


def keyboard(page: Page, viewer: Viewer) -> None:
    prepare(viewer)
    visit(page, viewer, "#/search?type=pocsag&check=failed")
    settled(page)
    expect(rows(page)).to_have_count(15)
    viewer.tab_to(page, page.get_by_role("button", name="Export 15 matches"))
    page.keyboard.press("Enter")
    expect(page.get_by_label("Format")).to_be_focused()
    page.keyboard.press("j")  # chooses JSON
    viewer.tab_to(page, page.get_by_role("dialog").get_by_role("button", name="Export", exact=True))
    with page.expect_download(timeout=20_000) as waiting:
        page.keyboard.press("Enter")
    assert keys(waiting.value) == stored(viewer, FAILED)
    viewer.tab_to(page, card(page).get_by_role("button", name="Dismiss"))
    page.keyboard.press("Enter")
    expect(page.locator("#exports")).to_have_count(0)
    expect(page.locator("#main")).to_be_focused()
