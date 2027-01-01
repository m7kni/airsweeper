"""Repair a stale link without losing evidence, then verify the repaired item."""

from uuid import uuid4

from playwright.sync_api import Page, expect
from psycopg.types.json import Jsonb

from tools.viewer.check_edits import activate
from tools.viewer.check_search import prepare, visit
from tools.viewer.run import Viewer

EDITS = True


def exercise(page: Page, viewer: Viewer, *, keys: bool) -> None:
    prepare(viewer)
    row = viewer.pg.execute("""SELECT e.event_key,min(r.uid::text) FROM radio.event e
        JOIN radio.recording r ON r.id=e.recording_id
        WHERE e.kind='message' GROUP BY e.event_key HAVING count(*)=1 ORDER BY e.event_key LIMIT 1""").fetchone()
    assert row
    key, recording = row
    book = str(uuid4())
    item = {
        "key": key,
        "recording": uuid4().hex,
        "verified": None,
        "evidence": "Retain this evidence",
    }
    viewer.pg.execute(
        "INSERT INTO viewer.edit(kind,subject,value,source) VALUES('collection',%s,%s,'hand')",
        (book, Jsonb({"revision": str(uuid4()), "name": "Link repair", "items": [item]})),
    )
    visit(page, viewer, f"#/collections?id={book}")
    expect(page.get_by_role("heading", name="Link repair")).to_be_visible()
    verdict = page.get_by_role("link", name="No verdict (1)")
    assert verdict.count() == 1, "Collections has no No verdict filter"
    press = activate(page, viewer, keys)
    press(verdict)
    press(page.get_by_role("button", name="Repair link"))
    expect(page.get_by_role("button", name="Repair link")).to_have_count(0)
    press(page.get_by_role("checkbox", name="Select item 1"))
    press(page.get_by_role("button", name="Verify selected"))
    expect(page.get_by_role("link", name="Verified (1)")).to_be_visible()
    reply = page.request.get(f"{viewer.url}api/v1/collections/{book}")
    [saved] = reply.json()["items"]
    assert saved == {**item, "recording": recording.replace("-", ""), "verified": True}


def check(page: Page, viewer: Viewer) -> None:
    exercise(page, viewer, keys=False)


def keyboard(page: Page, viewer: Viewer) -> None:
    exercise(page, viewer, keys=True)
