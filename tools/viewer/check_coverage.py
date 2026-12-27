"""Walk from a gap in word search to coverage, using the invented evening."""

from contextlib import contextmanager
from urllib.parse import parse_qs

from playwright.sync_api import Page, expect

from airsweeper.viewer import refresh
from tests.viewer.data.embeddings import gateway
from tools.viewer.check_search import arrive, catch_up, prepare, settled
from tools.viewer.run import Viewer

EDITS = True
TEXT = "Please move the vehicle"


@contextmanager
def viewer_settings(folder, pg):
    # Only the oldest message fits after the single-word search.
    pg.execute(
        """WITH pages AS (
          SELECT e.id, row_number() OVER (ORDER BY e.t,e.id) AS n
          FROM radio.event e JOIN radio.protocol p ON p.id=e.protocol_id
          WHERE p.name='pocsag' AND e.kind='message' AND e.checked='passed' AND NOT e.encrypted
        ), texts AS (
          SELECT id, CASE WHEN n=1 THEN %s ELSE 'Please send the equipment to gate ' || n END AS body
          FROM pages
        ) UPDATE radio.document SET text=body,text_hash=left(encode(sha256(convert_to(body,'UTF8')),'hex'),32)::uuid
          FROM texts WHERE event_id=texts.id""",
        (TEXT,),
    )
    with gateway(folder):
        yield "embedding_file='embedding.json'\n"


def check(page: Page, viewer: Viewer) -> None:
    prepare(viewer)
    page.goto(viewer.url + "#/search?q=unfindable&kind=call&check=none&receiver=EX-Receiver-1")
    settled(page)
    expect(page.get_by_text("have no searchable text", exact=False)).to_be_visible()
    page.get_by_role("button", name="Meaning", exact=True).click()
    expect(page.get_by_text("Meaning search is off.", exact=False)).to_be_visible()
    page.get_by_role("button", name="Exact", exact=True).click()
    settled(page)
    assert parse_qs(page.url.split("?")[1]) == {
        "q": ["unfindable"],
        "kind": ["call"],
        "check": ["none"],
        "receiver": ["EX-Receiver-1"],
    }
    arrive(viewer, "large", *("Example text" for _ in range(1001)))
    catch_up(viewer)
    page.get_by_role("link", name="Search coverage", exact=True).click()
    expect(page.get_by_role("table", name="Exact and fuzzy search")).to_be_visible()
    batch = page.get_by_role("button", name="Send batch for indexing")
    expect(batch).to_be_disabled()
    expect(page.get_by_text("names, addresses and health details", exact=False)).to_be_visible()
    expect(page.get_by_role("checkbox", name="Include transcripts", exact=False)).to_be_visible()
    page.get_by_role("checkbox", name="Enable meaning search", exact=False).check()
    page.get_by_role("spinbutton", name="Daily token limit").fill("6")
    with page.expect_request("**/coverage?after=*"):
        page.get_by_role("button", name="Save and estimate").click()
    expect(page.get_by_text("too long for the daily token limit", exact=False)).to_be_visible()
    expect(batch).to_be_enabled()
    page.goto(viewer.url + "#/search?q=car&mode=meaning&kind=message")
    expect(page.get_by_text("Choose Search to send", exact=False)).to_be_visible()
    sent = lambda: viewer.pg.execute(
        "SELECT kind FROM radio.embedding_send ORDER BY reserved"
    ).fetchall()
    assert not sent()
    page.get_by_role("button", name="Search", exact=True).click()
    expect(page.get_by_text("Some of the archive", exact=False)).to_be_visible()
    assert sent() == [("Query",)]
    page.get_by_role("link", name="Coverage and settings").click()
    expect(page.get_by_text("$0.00000013 spent", exact=False)).to_be_visible()
    batch.click()
    expect(page.get_by_text("Next batch: 0", exact=False)).to_be_visible()
    page.get_by_role("link", name="Back to search").click()
    expect(page.get_by_text(TEXT, exact=True)).to_be_visible()
    page.get_by_role("link", name="Coverage and settings").click()
    page.get_by_role("button", name="Turn off meaning search").click()
    expect(page.get_by_role("heading", name="Search by meaning is off")).to_be_visible()
    assert sent() == [("Query",), ("Message",)]


def keyboard(page: Page, viewer: Viewer) -> None:
    prepare(viewer)
    page.goto(viewer.url + "#/search?q=rain&mode=meaning")
    link = page.get_by_role("link", name="Coverage and settings")
    expect(link).to_be_visible()
    viewer.tab_to(page, link)
    # Keep the new recording uncounted until the page offers a refresh.
    viewer.pg.execute("SELECT pg_advisory_lock(%s)", (refresh._LOCK,))
    try:
        arrive(viewer, "pending", *("Example text" for _ in range(1001)))
        page.keyboard.press("Enter")
        update = page.get_by_role("button", name="Refresh coverage")
        expect(page.get_by_role("heading", name="Estimate pending")).to_be_visible()
    finally:
        viewer.pg.execute("SELECT pg_advisory_unlock(%s)", (refresh._LOCK,))
    catch_up(viewer)
    expect(page.get_by_role("table", name="Exact and fuzzy search")).to_be_visible()
    daily = page.get_by_role("spinbutton", name="Daily token limit")
    viewer.tab_to(page, daily)
    page.keyboard.press("ControlOrMeta+a")
    page.keyboard.type("7")
    viewer.tab_to(page, update)
    page.keyboard.press("Enter")
    expect(page.get_by_role("heading", name="Next batch")).to_be_visible()
    expect(daily).to_have_value("7")
    expect(update).to_be_focused()
    expect(page.get_by_text("Unsaved changes", exact=False)).to_be_visible()
    viewer.tab_to(page, page.get_by_role("link", name="Back to search"))
    page.keyboard.press("Enter")
    expect(page.get_by_text("Meaning search is off.", exact=False)).to_be_visible()
    expect(page.get_by_role("searchbox", name="Search", exact=True)).to_have_value("rain")
