"""Navigate two results with the same public key but different recordings."""

from datetime import UTC, datetime

from playwright.sync_api import Page, expect

from airsweeper.viewer import migrate
from tests.viewer import data
from tools.viewer.check_calls import load
from tools.viewer.check_detail_neighbours import query
from tools.viewer.check_edits import activate
from tools.viewer.check_search import prepare, rows, settled, visit
from tools.viewer.run import Viewer

SEARCH = "#/search?q=triage&kind=message&sort=-t"


def exercise(page: Page, viewer: Viewer, keys: bool) -> None:
    start = datetime(2025, 7, 12, 13, tzinfo=UTC)
    first = data.Recording("triage-one", "EX-Receiver-1", start, data.PAGER)
    second = data.Recording("triage-two", "EX-Receiver-2", start, data.PAGER)
    first.heard("pocsag", 40, decoded={"text": "Triage first"})
    second.heard("pocsag", 30, decoded={"text": "Triage second"})
    second.heard("pocsag", 20, decoded={"text": "Triage last"})
    load(viewer, first, second)
    # The normal ingest deduplicates these UUIDs. Reproduce an imported shared key explicitly.
    with viewer.pg.transaction():
        migrate.apply(viewer.pg, "radio")
    viewer.pg.execute("DROP INDEX radio.event_uid")
    viewer.pg.execute("""UPDATE radio.event AS dst SET uid=src.uid, event_key_bytes=src.event_key_bytes
        FROM radio.event AS src JOIN radio.document AS a ON a.event_id=src.id, radio.document AS b
        WHERE a.text='Triage first' AND b.text='Triage second' AND b.event_id=dst.id""")
    destinations = [
        {"item": [key], "rec": [rec.hex]}
        for key, rec in viewer.pg.execute("""SELECT e.event_key,r.uid
            FROM radio.event e JOIN radio.recording r ON r.id=e.recording_id
            JOIN radio.document d ON d.event_id=e.id WHERE d.text LIKE 'Triage %' ORDER BY e.t DESC""")
    ]
    assert len(destinations) == 3 and destinations[0]["item"] == destinations[1]["item"]
    assert destinations[0]["rec"] != destinations[1]["rec"]
    assert destinations[1]["item"] != destinations[2]["item"]
    prepare(viewer)
    visit(page, viewer, SEARCH)
    settled(page)
    results = rows(page)
    expect(results).to_have_count(3)
    panel = page.locator("#panel")
    next_item = panel.get_by_role("button", name="Next item")
    previous_item = panel.get_by_role("button", name="Previous item")
    press = activate(page, viewer, keys)

    def selected(index: int) -> bool:
        params = query(page.url)
        return all(params.get(name) == value for name, value in destinations[index].items())

    press(results.nth(1))
    assert selected(1)
    press(next_item)
    assert selected(2), "Next from the second recording must reach the distinct third result"
    expect(next_item).to_be_focused()
    press(previous_item)
    assert selected(1)
    expect(previous_item).to_be_focused()
    press(previous_item)
    assert selected(0)
    press(next_item)
    assert selected(1)
    expect(page.locator("#view .rows .open")).to_have_count(1)
    expect(page.locator("#view .rows .open")).to_contain_text("Triage second")

    # A fresh permalink has no remembered DOM opener. Closing still returns to its exact row.
    item, rec = (destinations[1][name][0] for name in ("item", "rec"))
    visit(page, viewer, f"{SEARCH}&item={item}&rec={rec}")
    settled(page)
    expect(page.locator("#view .rows .open")).to_have_count(1)
    press(panel.get_by_role("button", name="Close details"))
    expect(panel).to_be_hidden()
    expect(results.nth(1)).to_be_focused()


def check(page: Page, viewer: Viewer) -> None:
    exercise(page, viewer, False)


def keyboard(page: Page, viewer: Viewer) -> None:
    exercise(page, viewer, True)
