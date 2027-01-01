"""Manage a job and download a real export from the invented Operations viewer."""

from __future__ import annotations

from urllib.parse import urlsplit

from playwright.sync_api import Page, expect

from tools.viewer.check_edits import activate
from tools.viewer.check_export import keys
from tools.viewer.check_search import prepare, visit
from tools.viewer.run import Viewer

EDITS = True


def exercise(page: Page, viewer: Viewer, *, keyboard: bool) -> None:
    prepare(viewer)
    row = viewer.pg.execute("""SELECT e.event_key,r.uid FROM radio.event e
        JOIN radio.recording r ON r.id=e.recording_id WHERE e.kind='message' AND NOT e.encrypted
        ORDER BY e.id LIMIT 1""").fetchone()
    assert row
    key, recording = row
    site = urlsplit(viewer.url)
    created = page.request.post(
        viewer.url + "api/v1/exports",
        headers={"Origin": f"{site.scheme}://{site.netloc}"},
        data={"format": "json", "items": [{"key": key, "recording": recording.hex}]},
    )
    assert created.ok, created.text()
    export = created.json()["id"]
    [(job,)] = viewer.pg.execute("""INSERT INTO viewer.job(kind,spec,progress,total)
        VALUES('example','{}',2,7) RETURNING id""").fetchall()

    visit(page, viewer, "#/recordings?tab=operations")
    expect(page.get_by_text("Embeddings count sends", exact=False)).to_be_visible()
    table = page.get_by_role("table", name="Background jobs")
    assert table.count() == 1, "Recordings Operations has no background jobs table"
    press = activate(page, viewer, keyboard)
    waiting = table.get_by_role("row").filter(has_text=job.hex[:8])
    expect(waiting.get_by_role("progressbar")).to_have_attribute("value", "2")
    expect(waiting.get_by_role("progressbar")).to_have_attribute("max", "7")
    expect(waiting.locator("time")).to_have_count(1)
    expect(waiting.get_by_role("button", name="Download export")).to_have_count(0)
    pause, resume = (
        waiting.get_by_role("button", name=name) for name in ("Pause job", "Resume job")
    )
    press(pause)
    expect(resume).to_be_focused()
    expect(waiting).to_contain_text("Paused")
    press(resume)
    expect(pause).to_be_focused()
    expect(waiting).to_contain_text("Waiting")

    press(page.get_by_role("link", name="Open Jobs Centre"))
    expect(page.get_by_role("heading", name="Jobs Centre", exact=True)).to_be_visible()
    expect(page.get_by_role("link", name="Jobs Centre", exact=True)).to_have_attribute(
        "aria-current", "page"
    )
    assert page.url.endswith("#/jobs")
    page.reload()
    expect(waiting).to_be_visible()
    press(waiting.get_by_role("button", name="Cancel job"))
    dialog = page.get_by_role("dialog", name="Cancel this job?")
    confirm = dialog.get_by_role("button", name="Cancel job", exact=True)
    press(confirm)
    expect(waiting).to_contain_text("Cancelled")
    expect(waiting.get_by_role("button")).to_have_count(0)

    completed = table.get_by_role("row").filter(has_text=export[:8])
    download = completed.get_by_role("button", name="Download export")
    expect(download).to_be_visible(timeout=20_000)
    expect(completed.locator("time")).to_have_count(3)
    expect(completed.get_by_role("button")).to_have_count(1)
    with page.expect_download() as file:
        press(download)
    assert keys(file.value) == [key]
    press(page.get_by_role("link", name="Recordings Operations"))
    expect(table).to_be_visible()
    assert page.url.endswith("#/recordings?tab=operations")


def check(page: Page, viewer: Viewer) -> None:
    exercise(page, viewer, keyboard=False)


def keyboard(page: Page, viewer: Viewer) -> None:
    exercise(page, viewer, keyboard=True)
