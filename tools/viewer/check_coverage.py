"""Walk from a gap in word search to coverage, using the invented evening."""

import os
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qs
from zoneinfo import ZoneInfo

from playwright.sync_api import Page, expect

from airsweeper.viewer import refresh
from tests.viewer.data.embeddings import gateway
from tests.viewer.test_search import transcribe
from tools.viewer.check_calls import keys
from tools.viewer.check_search import arrive, box, catch_up, prepare, settled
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
          SELECT id, CASE WHEN n<=2 THEN %s ELSE 'Please send the equipment to gate ' || n END AS body
          FROM pages
        ) UPDATE radio.document SET text=body,text_hash=left(encode(sha256(convert_to(body,'UTF8')),'hex'),32)::uuid
          FROM texts WHERE event_id=texts.id""",
        (TEXT,),
    )
    with gateway(folder):
        yield "embedding_file='embedding.json'\n"


def check(page: Page, viewer: Viewer) -> None:
    # The later pager message shares its words with two earlier calls.
    calls = keys(viewer)
    repeated = "Please send the equipment to gate 250"
    transcribe(viewer, calls["ex-000.mp3"], "example", TEXT)
    pair, single = "Please move the equipment", "Please send the vehicle"
    for name in ("ex-001.mp3", "ex-002.mp3"):
        transcribe(viewer, calls[name], "example", repeated)
        transcribe(viewer, calls[name], "second", pair)
    transcribe(viewer, calls["ex-002.mp3"], "third", single)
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
    hours = page.get_by_role("table", name="Searchable text by recording hour")
    expect(hours).to_be_visible()
    date = page.get_by_label("Recording date (London)")
    original_day = date.input_value()
    date.fill("2020-01-01")
    page.get_by_role("button", name="Show hours").click()
    expect(
        page.get_by_role("status").filter(has_text="No messages or calls counted")
    ).to_be_visible()
    expect(hours).to_have_count(0)
    date.fill(original_day)
    page.get_by_role("button", name="Show hours").click()
    first_hour = hours.get_by_role("link").first
    expect(first_hour).to_be_visible()
    start = first_hour.locator("..").get_attribute("datetime")
    assert start is not None
    hour = datetime.fromisoformat(start).astimezone(ZoneInfo("Europe/London"))
    expect(first_hour).to_contain_text(hour.strftime("%H:%M:%S %Z"))
    first_hour.click()
    settled(page)
    window = parse_qs(page.url.split("?")[1])
    assert window["kind"] == ["message", "call"]
    assert window["from"] == [start]
    assert datetime.fromisoformat(window["to"][0]) - datetime.fromisoformat(
        window["from"][0]
    ) == timedelta(hours=1)
    page.go_back()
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
    hybrid = page.get_by_role("checkbox", name="Hybrid ranking")
    expect(hybrid).to_be_checked()
    for enabled in (False, True):
        with page.expect_response("**/meaning/query") as preview:
            hybrid.set_checked(enabled)
        asked = preview.value.request.post_data_json
        assert asked["send"] is False and asked["hybrid"] is enabled and "after" not in asked
        expect(page.get_by_text("Choose Search to send", exact=False)).to_be_visible()
    assert not sent()
    page.get_by_role("button", name="Search", exact=True).click()
    expect(page.get_by_text("Some of the archive", exact=False)).to_be_visible()
    assert sent() == [("Query",)]
    page.get_by_role("link", name="Coverage and settings").click()
    expect(page.get_by_text("$0.00000013 spent", exact=False)).to_be_visible()
    batch.click()
    expect(page.get_by_text("Next batch: 0", exact=False)).to_be_visible()
    expect(page.get_by_text("1 matched vectors · 1 orphaned", exact=False)).to_be_visible()
    expect(page.get_by_text("Some current passages have no compatible vector.")).to_be_visible()
    page.get_by_role("link", name="Back to search").click()
    expect(page.get_by_text(TEXT, exact=True)).to_be_visible()
    page.get_by_text(TEXT, exact=True).click()
    links = page.get_by_role("region", name="Results").get_by_role("link", name="Message")
    expect(links).to_have_count(2)
    addresses = [parse_qs(link.get_attribute("href").split("?")[1]) for link in links.all()]
    assert all(address["rec"] and address["item"] for address in addresses)
    assert addresses[0]["item"] != addresses[1]["item"]
    # Give the query another page of tied matches without spending any more of the allowance.
    viewer.pg.execute("""INSERT INTO embedding(text_hash,model,vec)
        SELECT left(encode(digest,'hex'),32)::uuid,b.model,b.vec FROM
          ((SELECT DISTINCT digest FROM viewer_derived.coverage_passage
            WHERE protocol='pocsag' ORDER BY digest LIMIT 52)
           UNION SELECT digest FROM viewer_derived.coverage_passage WHERE field='Transcript') x
        CROSS JOIN (SELECT model,vec FROM embedding LIMIT 1) b ON CONFLICT DO NOTHING""")
    page.reload()
    more = page.get_by_role("button", name="More", exact=True)
    expect(more).to_be_visible()
    results = page.get_by_role("region", name="Results").locator("summary")
    expect(results).to_have_count(50)
    # Meaning is a search list too. Select an entire passage, including both hearings.
    region = page.get_by_role("region", name="Results")
    expect(region.get_by_role("group", name="Filters in use")).to_be_visible()
    page.keyboard.press("j")
    expect(results.first).to_be_focused()
    page.keyboard.press("j")
    expect(results.nth(1)).to_be_focused()
    page.keyboard.press("k")
    expect(results.first).to_be_focused()
    page.keyboard.press("Enter")
    expect(page.locator("#panel")).to_be_visible()
    page.keyboard.press("Escape")
    expect(page.locator("#panel")).to_be_hidden()
    more.click()
    expect(more).to_be_hidden()
    expect(results.nth(50)).to_be_focused()
    texts = results.locator("span").all_text_contents()
    assert len(texts) > 50 and len(set(texts)) == len(texts) and TEXT in texts
    group = region.get_by_role("checkbox", name=f"Select: {TEXT}", exact=True)
    group.check()
    expect(region.get_by_text("1 selected (2 items)", exact=True)).to_be_visible()
    expect(region.get_by_role("button", name="Add selected to collection")).to_be_visible()
    if folder := os.getenv("DISCOVER_SHOTS"):
        page.screenshot(path=Path(folder) / f"meaning-{viewer.theme}.png")
    group.uncheck()
    for width in (1920, 1440):
        page.set_viewport_size({"width": width, "height": 900})
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    page.get_by_text(TEXT, exact=True).click()
    expect(links).to_have_count(2)
    links.first.click()
    expect(page.locator("#panel")).to_be_visible()
    assert parse_qs(page.url.split("?")[1]) == addresses[0]
    page.go_back()

    viewer.pg.execute("UPDATE embedding_control SET speech=true")
    page.goto(viewer.url + "#/search?q=car&mode=meaning")
    page.get_by_text(repeated, exact=True).click()
    expect(links).to_have_count(1)
    expect(
        page.get_by_role("region", name="Results").get_by_role("link", name="Call")
    ).to_have_count(2)
    more.click()
    expect(more).to_be_hidden()
    # Two passage groups share their newest call. Count each selected call once.
    both = region.get_by_role("checkbox", name=f"Select: {pair}", exact=True)
    one = region.get_by_role("checkbox", name=f"Select: {single}", exact=True)
    both.check()
    one.check()
    expect(region.get_by_text("2 selected (2 items)", exact=True)).to_be_visible()
    one.uncheck()
    expect(both).to_be_checked()
    expect(region.get_by_text("1 selected (2 items)", exact=True)).to_be_visible()
    both.uncheck()
    one.check()
    expect(region.get_by_text("1 selected (1 item)", exact=True)).to_be_visible()
    one.uncheck()
    with page.expect_response("**/listening/pool") as pool:
        page.get_by_role("button", name="Listening test", exact=True).click()
    assert pool.value.status == 201
    chosen = pool.value.request.post_data_json["items"]
    expected = [calls["ex-000.mp3"], calls["ex-002.mp3"]]
    assert sorted(item["key"] for item in chosen) == sorted(expected), (
        f"Expected the newest call for each of two texts, got {len(chosen)} calls"
    )
    page.wait_for_url("**/#/listening?selection=*")
    page.go_back()
    page.get_by_role("link", name="Coverage and settings").click()
    page.get_by_role("button", name="Turn off meaning search").click()
    expect(page.get_by_role("heading", name="Search by meaning is off")).to_be_visible()
    expect(
        page.get_by_text("Eligible passages are waiting for vectors.", exact=False)
    ).to_be_visible()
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
    expect(box(page)).to_have_value("rain")
