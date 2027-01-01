"""Control an older job from both views after it falls outside the recent table."""

from playwright.sync_api import Page, expect

from tools.viewer.check_edits import activate
from tools.viewer.check_search import visit
from tools.viewer.run import Viewer

EDITS = True


def exercise(page: Page, viewer: Viewer, *, keys: bool) -> None:
    [(job,)] = viewer.pg.execute(
        "INSERT INTO viewer.job(kind,spec) VALUES('example','{}') RETURNING id"
    ).fetchall()
    viewer.pg.execute("""INSERT INTO viewer.job(kind,spec,state)
        SELECT 'example','{}','done' FROM generate_series(1,100)""")
    visit(page, viewer, "#/jobs")
    table = page.get_by_role("table", name="Background jobs")
    expect(table.get_by_role("row")).to_have_count(101)  # header plus the 100 recent jobs
    expect(table.get_by_text(job.hex[:8], exact=True)).to_have_count(0)
    pause = page.get_by_role("button", name=f"Pause job {job.hex[:8]}", exact=True)
    resume = page.get_by_role("button", name=f"Resume job {job.hex[:8]}", exact=True)
    assert pause.count() == 1, "Jobs Centre dropped the offered action for an older job"
    press = activate(page, viewer, keys)
    press(pause)
    expect(resume).to_be_focused()
    [[paused]] = viewer.pg.execute(
        "SELECT spec ? '_paused' FROM viewer.job WHERE id=%s", (job,)
    ).fetchall()
    assert paused

    press(page.get_by_role("link", name="Recordings Operations", exact=True))
    expect(table.get_by_role("row")).to_have_count(101)
    expect(table.get_by_text(job.hex[:8], exact=True)).to_have_count(0)
    press(resume)
    expect(pause).to_be_focused()
    [[paused]] = viewer.pg.execute(
        "SELECT spec ? '_paused' FROM viewer.job WHERE id=%s", (job,)
    ).fetchall()
    assert not paused


def check(page: Page, viewer: Viewer) -> None:
    exercise(page, viewer, keys=False)


def keyboard(page: Page, viewer: Viewer) -> None:
    exercise(page, viewer, keys=True)
