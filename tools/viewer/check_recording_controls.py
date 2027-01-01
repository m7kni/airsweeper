"""Sort and filter recordings, processing and search coverage using invented totals."""

from __future__ import annotations

from datetime import datetime, timedelta
from urllib.parse import parse_qs

from playwright.sync_api import Locator, Page, expect

from airsweeper.harvest import leases
from tests.viewer.data import servers
from tools.viewer.check_recordings import _job
from tools.viewer.check_search import arrive, prepare
from tools.viewer.run import Viewer

FIRST, SECOND, EARLIER = (f"{n:032x}" for n in (101, 102, 103))


def _fixture(viewer: Viewer) -> None:
    pg = viewer.pg
    arrive(viewer, "control-messages", *("Example text" for _ in range(1001)))
    for uid, clock, seconds in (
        (FIRST, "10:00", 90),
        (SECOND, "09:00", 10),
        (EARLIER, "08:00", 2),
        (f"{104:032x}", "07:45", 30),
    ):
        pg.execute(
            """INSERT INTO recording(uid,path,radio,start,seconds,centre_hz,rate)
            VALUES(%s,%s,'EX-Receiver-1',%s,%s,150000000,2400000)""",
            (uid, f"/invented/control-{uid}", f"2025-10-26T{clock}Z", seconds),
        )
    pg.execute(leases.SCHEMA, prepare=False)
    pg.execute("""CREATE TABLE harvest_source(source text PRIMARY KEY,
        recording_id int UNIQUE NOT NULL REFERENCES recording ON DELETE CASCADE,
        digest text NOT NULL,loader int NOT NULL)""")
    _job(viewer, 1, "error", "trunk", error="'WorkerExit'")
    _job(viewer, 2, "done", "evening", digest="'example'", loaded="now()")
    pg.execute("UPDATE harvest_job SET attempt=12 WHERE ordinal=1")
    pg.execute(f"GRANT SELECT ON ALL TABLES IN SCHEMA radio TO {servers.READER}")
    prepare(viewer)
    pg.execute(
        """WITH s AS (INSERT INTO viewer_derived.clip_set
            (recording,plan,ordinal,attempt,published,state) VALUES (%s,'example',1,1,true,'available')
            RETURNING id) INSERT INTO viewer_derived.spectrum
            (set_id,low_hz,high_hz,seconds,levels,bytes,sha256,index_bytes,index_sha256,state,seen)
            SELECT id,149000000,151000000,2,'[]',1200,'example',34,'example','available',0 FROM s""",
        (EARLIER,),
    )
    pg.execute("""INSERT INTO viewer_derived.plan VALUES
        ('EX-Receiver-1','2025-10-25T21:00Z','2025-10-25T23:00Z',149000000,151000000)""")
    pg.execute(
        """INSERT INTO viewer_derived.coverage_field VALUES
        (%s,'2025-10-26','Speech','Example speech',12345,1,10,12334,'2025-10-26T00:30Z'),
        (%s,'2025-10-26','Speech','Example other',90,90,0,0,NULL),
        (%s,'2025-10-26','Message','Example other',5,0,0,5,NULL)""",
        (FIRST, FIRST, FIRST),
    )
    pg.execute("INSERT INTO radio.budget(day,tokens,dollars) VALUES(current_date,12345,0.01766037)")


def _exercise(page: Page, viewer: Viewer, *, keyboard_only: bool) -> None:
    def activate(target: Locator) -> None:
        expect(target).to_be_visible()
        if keyboard_only:
            viewer.tab_to(page, target)
            page.keyboard.press("Enter")
        else:
            target.click()

    def choose(target: Locator, value: str) -> None:
        expect(target).to_be_visible()
        if keyboard_only:
            index = target.evaluate(
                "(el, value) => [...el.options].findIndex(o => o.value === value)", value
            )
            assert index >= 0
            viewer.tab_to(page, target)
            page.keyboard.press("Space")
            page.keyboard.press("Home")
            for _ in range(index):
                page.keyboard.press("ArrowDown")
            page.keyboard.press("Enter")
        else:
            target.select_option(value)
        expect(target).to_have_value(value)

    _fixture(viewer)
    page.goto(viewer.url + "#/recordings?limit=2&from=2025-10-26T07:30Z")
    table = page.get_by_role("table", name="Recordings", exact=True)
    rows = table.locator("tbody tr:visible")

    def recording(row: Locator, uid: str) -> Locator:
        return row.locator(f'a[href="#/recordings?recording={uid}"]')

    expect(recording(rows.first, FIRST)).to_be_visible()
    length = table.get_by_role("columnheader", name="Length", exact=True)
    sort_length = length.get_by_role("button", name="Length", exact=True)
    assert sort_length.is_visible(), "Recordings Length has no keyboard-operable sort control"
    activate(sort_length)
    expect(length).to_have_attribute("aria-sort", "ascending")
    expect(recording(rows.first, SECOND)).to_be_visible()
    expect(rows).to_have_count(2)
    if keyboard_only:
        expect(sort_length).to_be_focused()
    expect(page.get_by_text("Sort and filter loaded recordings", exact=False)).to_be_visible()
    reset = page.get_by_role("button", name="All loaded recordings")
    spectrum = page.get_by_role("button", name="Has spectrum")
    activate(spectrum)
    expect(rows).to_have_count(0)
    activate(page.get_by_role("button", name="Show more"))
    expect(spectrum).to_have_attribute("aria-pressed", "true")
    expect(rows).to_have_count(1)
    expect(recording(rows.first, EARLIER)).to_be_visible()
    expect(rows.first).to_contain_text("1,234 B catalogued")
    activate(reset)
    expect(recording(rows.first, EARLIER)).to_be_visible()
    expect(rows).to_have_count(4)
    activate(sort_length)
    expect(length).to_have_attribute("aria-sort", "descending")
    expect(recording(rows.first, FIRST)).to_be_visible()
    activate(page.get_by_role("button", name="Has failures"))
    expect(rows).to_have_count(0)
    expect(page.get_by_role("button", name="Show more")).to_be_hidden()
    activate(reset)
    expect(rows).to_have_count(4)
    activate(rows.first.get_by_role("link", name="Open in Workbench"))
    page.wait_for_url(f"**/#/workbench?recording={FIRST}")
    expect(page.get_by_role("link", name="Recording details")).to_have_attribute(
        "href", f"#/recordings?recording={FIRST}"
    )
    activate(page.get_by_role("link", name="Recording details"))
    expect(page.get_by_role("link", name="See its spectrum")).to_be_visible()

    page.goto(viewer.url + "#/recordings?from=2025-10-25T17:00Z&to=2025-10-26T11:00Z")
    gaps = page.get_by_text("gaps and overlaps as a table")
    activate(gaps)
    expect(page.get_by_role("table", name="Gaps and overlaps")).to_contain_text(
        "Planned, not loaded yet"
    )
    activate(page.get_by_role("button", name="Has failures"))
    expect(rows).to_have_count(1)
    expect(rows.first).to_contain_text("Decoder failed")

    activate(page.get_by_role("link", name="Processing", exact=True))
    jobs = page.get_by_role("table", name="Processing jobs")
    job_rows = jobs.locator("tbody tr")
    expect(job_rows.first).to_contain_text("Failed")
    attempt = jobs.get_by_role("columnheader", name="Attempt")
    activate(attempt.get_by_role("button", name="Attempt"))
    expect(attempt).to_have_attribute("aria-sort", "ascending")
    expect(job_rows.first).to_contain_text("Done")
    activate(page.get_by_role("link", name="Failed: 1"))
    expect(job_rows).to_have_count(1)
    expect(job_rows.first).to_contain_text("Failed")

    page.goto(viewer.url + "#/coverage?from=2025-10-26T00:00Z")
    text = page.get_by_role("region", name="Exact and fuzzy search", exact=True)
    covered = text.get_by_role("table").locator("tbody tr:visible")
    possible = text.get_by_role("columnheader", name="Possible")
    order = possible.get_by_role("button", name="Possible")
    activate(order)
    activate(order)
    expect(possible).to_have_attribute("aria-sort", "descending")
    expect(covered.first).to_contain_text("12,345")
    expect(covered.first).to_contain_text("01:30:00 BST")
    expect(page.get_by_text("$0.02 spent", exact=False)).to_be_visible()
    status = text.get_by_label("Status")
    choose(status, "waiting")
    expect(covered.filter(has_text="Example other")).to_have_count(1)
    choose(text.get_by_label("Field"), "Speech")
    expect(covered).to_have_count(1)
    expect(covered.first).to_contain_text("Example speech")
    choose(text.get_by_label("Model"), "Example other")
    expect(covered).to_have_count(0)
    choose(status, "")
    expect(covered.first).to_contain_text("90")
    choose(text.get_by_label("Model"), "")
    choose(status, "failed")
    expect(covered).to_have_count(1)
    expect(covered.first).to_contain_text("Example speech")
    choose(page.get_by_label("Times in"), "UTC")
    expect(covered.filter(has_text="Example speech")).to_contain_text("00:30:00 UTC")

    hours = page.get_by_role("table", name="Searchable text by recording hour")
    hour = hours.get_by_role("link").first
    expect(hour).to_be_visible()
    label = hour.inner_text()
    activate(hour)
    query = parse_qs(page.url.split("?", 1)[1])
    assert query["kind"] == ["message", "call"]
    assert query["from"] == [label[:16].replace(" ", "T") + ":00Z"]
    assert datetime.fromisoformat(query["to"][0]) - datetime.fromisoformat(
        query["from"][0]
    ) == timedelta(hours=1)


def check(page: Page, viewer: Viewer) -> None:
    _exercise(page, viewer, keyboard_only=False)


def keyboard(page: Page, viewer: Viewer) -> None:
    _exercise(page, viewer, keyboard_only=True)
