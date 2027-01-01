"""Read the real worker's archive vector count in Coverage."""

from datetime import datetime, timedelta
from time import monotonic, sleep

from playwright.sync_api import Page, expect

from tools.viewer.run import Viewer

EDITS = True


def viewer_settings(folder, pg):
    # Seed before the server starts so its first scheduled worker pass sees an archive.
    pg.execute("""WITH models AS (
        INSERT INTO radio.embedding_model(name,dimensions) VALUES ('example model',2),('other model',3)
        RETURNING id,dimensions
    ), document AS (
        SELECT text_hash FROM radio.document WHERE part='message' ORDER BY text_hash LIMIT 1
    )
    INSERT INTO radio.embedding(text_hash,model,vec)
    SELECT md5('invented archive vector '||n)::uuid,id,'[0,1]'::halfvec
    FROM generate_series(1,11050) n CROSS JOIN models WHERE dimensions=2
    UNION ALL SELECT text_hash,id,'[0,1]'::halfvec FROM document CROSS JOIN models""")
    return ""


def _open(page: Page, viewer: Viewer) -> None:
    deadline = monotonic() + 15
    while not viewer.pg.execute(
        "SELECT 1 FROM viewer_derived.archive_total WHERE name='embedding'"
    ).fetchone():
        assert monotonic() < deadline, "The worker did not publish archive vector coverage"
        sleep(0.05)
    page.goto(viewer.url + "#/coverage")
    _counts(page)


def _counts(page: Page) -> None:
    table = page.get_by_role("table", name="Vector coverage by model")
    matched = table.get_by_role("row", name="example model", exact=False)
    expect(matched.get_by_role("cell")).to_have_text(["1", "11,050", "0"])
    incompatible = table.get_by_role("row", name="other model", exact=False)
    expect(incompatible.get_by_role("cell")).to_have_text(["0", "0", "1"])
    hashes = page.get_by_role("table", name="Document hash coverage")
    expect(hashes.get_by_role("columnheader", name="Distinct hashes")).to_be_visible()
    expect(page.get_by_text("not the whole index", exact=False)).to_have_count(0)


def check(page: Page, viewer: Viewer) -> None:
    _open(page, viewer)
    counted = page.get_by_text("Whole index as of", exact=False).get_by_role("time")
    as_of = counted.get_attribute("datetime")
    assert as_of is not None
    # Age the display, not the database or worker. Refresh still shows that same count.
    page.clock.set_fixed_time(datetime.fromisoformat(as_of) + timedelta(minutes=8))
    page.get_by_role("button", name="Refresh coverage").click()
    _counts(page)
    expect(counted).to_have_attribute("datetime", as_of)
    expect(page.get_by_text("8 min ago", exact=False)).to_be_visible()
    expect(page.get_by_text("may be out of date", exact=False)).to_be_visible()


def keyboard(page: Page, viewer: Viewer) -> None:
    _open(page, viewer)
    refresh = page.get_by_role("button", name="Refresh coverage")
    viewer.tab_to(page, refresh)
    with page.expect_response("**/api/v1/coverage"):
        page.keyboard.press("Enter")
    _counts(page)
    expect(refresh).to_be_focused()
