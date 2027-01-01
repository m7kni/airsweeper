"""Read invented pause histograms through the read-only viewer and its Operations tab."""

from datetime import UTC, datetime

from playwright.sync_api import Page, expect

from airsweeper.viewer import migrate
from tests.viewer.data import Recording, servers
from tools.viewer.check_calls import load
from tools.viewer.run import Viewer

PATH = "api/v1/calls/grouping-diagnostics"
OPS = "#/recordings?tab=operations"
PANEL = "Conversation pause diagnostics"
JOBS_UNAVAILABLE = "Background jobs are not installed in this search copy."


def _reply(page: Page, viewer: Viewer) -> dict:
    reply = page.request.get(viewer.url + PATH)
    assert reply.ok, "Conversation grouping diagnostics GET did not return 200"
    return reply.json()


def _load(viewer: Viewer) -> None:
    viewer.pg.execute("""INSERT INTO radio.conversation_limits VALUES ('am', 7.25), ('nfm', 1.75)
        ON CONFLICT(mode) DO UPDATE SET seconds=excluded.seconds""")
    made = Recording(
        "pause-example", "EX-Receiver-Pause", datetime(2025, 8, 3, tzinfo=UTC), 100_000_000
    )
    for start in (10, 11.25, 13.5, 74.5, 136):
        made.add("calls", "nfm", start, seconds=1, status="ok", ctcss_hz=100)
    for start in (10, 13):
        made.add("calls", "am", start, 1, seconds=1, status="ok")
    load(viewer, made)


def _job_report(page: Page, viewer: Viewer) -> dict:
    reply = page.request.get(viewer.url + "api/v1/jobs?controls=1")
    assert reply.ok, f"Background jobs GET returned {reply.status}"
    return reply.json()


def _install_job(viewer: Viewer) -> None:
    # Use the real migrations and reader grants, without enabling writes or a viewer worker.
    with viewer.pg.transaction():
        migrate.lock(viewer.pg)
        migrate.finish(viewer.pg, servers.READER)
        viewer.pg.execute(
            "INSERT INTO viewer.job(kind,spec,progress,total) VALUES('example','{}',2,7)"
        )


def _expect_job(page: Page) -> None:
    table = page.get_by_role("table", name="Background jobs")
    expect(table.get_by_role("progressbar")).to_have_attribute("value", "2")
    expect(table.get_by_role("progressbar")).to_have_attribute("max", "7")
    expect(table.get_by_role("button")).to_have_count(0)


def check(page: Page, viewer: Viewer) -> None:
    pg = viewer.pg
    # The starting copy has only the loader schema. No worker or edit database is installed.
    assert _job_report(page, viewer) == {
        "jobs": [],
        "available": False,
        "writable": False,
        "actions": [],
    }
    pg.execute(
        "TRUNCATE radio.conversation_gaps,radio.conversation_build,radio.conversation_window"
    )
    assert _reply(page, viewer) == {
        "available": True,
        "has_windows": False,
        "build_version": None,
        "truncated": False,
        "histograms": [],
    }
    pg.execute("ALTER TABLE radio.conversation_gaps RENAME TO example_old_gaps")
    assert _reply(page, viewer)["available"] is False
    page.goto(viewer.url + OPS)
    page.locator("summary").filter(has_text=PANEL).click()
    expect(
        page.get_by_role("status").filter(has_text="Pause diagnostics are unavailable")
    ).to_be_visible()
    expect(page.get_by_role("button", name="Refresh queues")).to_be_visible()
    job_status = page.get_by_role("status").filter(has_text=JOBS_UNAVAILABLE)
    expect(job_status).to_be_visible()
    page.get_by_role("link", name="Open Jobs Centre").click()
    expect(page.get_by_role("heading", name="Jobs Centre")).to_be_visible()
    expect(job_status).to_be_visible()
    pg.execute("ALTER TABLE radio.example_old_gaps RENAME TO conversation_gaps")
    _install_job(viewer)
    page.goto(viewer.url + OPS)
    _expect_job(page)
    page.locator("summary").filter(has_text=PANEL).click()
    expect(
        page.get_by_role("status").filter(has_text="No conversations have been grouped")
    ).to_be_visible()

    _load(viewer)
    # A newer setting must not relabel the histogram from the last completed build.
    pg.execute("UPDATE radio.conversation_limits SET seconds=2.75 WHERE mode='nfm'")
    reply = _reply(page, viewer)
    assert reply["has_windows"] is True and reply["build_version"] > 0 and not reply["truncated"]
    selected = {(one["mode"], one["reason"]): one for one in reply["histograms"]}
    assert selected["nfm", "channel and tone"] == {
        "mode": "nfm",
        "reason": "channel and tone",
        "limit_seconds": 1.75,
        "buckets": [{"through_seconds": end, "count": 1} for end in (0.5, 1.5, 60, None)],
    }
    assert selected["am", "channel"] == {
        "mode": "am",
        "reason": "channel",
        "limit_seconds": 7.25,
        "buckets": [{"through_seconds": 2, "count": 1}],
    }

    # Fill enough whole series to cross the response budget. The API never plots a partial series.
    pg.execute("""INSERT INTO radio.conversation_gaps
        SELECT 'example-mode-' || mode,'channel',half,1 FROM generate_series(1,70) mode
        CROSS JOIN generate_series(1,121) half""")
    bounded = _reply(page, viewer)
    assert bounded["truncated"] is True
    series = [one for one in bounded["histograms"] if one["mode"].startswith("example-mode-")]
    assert 0 < len(series) < 70 and all(len(one["buckets"]) == 121 for one in series)
    pg.execute("DELETE FROM radio.conversation_gaps WHERE mode LIKE 'example-mode-%'")

    page.reload()
    page.locator("summary").filter(has_text=PANEL).click()
    choice = page.get_by_role("combobox", name="Mode and grouping reason")
    choice.select_option(label="NFM · channel and tone")
    expect(page.get_by_text("Pause limit used: 1.75 s", exact=False)).to_be_visible()
    expect(page.get_by_role("img", name="Pause histogram")).to_be_visible()
    page.locator("summary").filter(has_text="Pause counts").click()
    table = page.get_by_role("table", name="Pause counts by half-second range")
    expect(table.get_by_role("row", name="Over 60 s 1")).to_be_visible()
    print("Read real writer buckets, including 60 s and overflow, beside the applied cutoff")


def keyboard(page: Page, viewer: Viewer) -> None:
    _install_job(viewer)
    _load(viewer)
    assert _reply(page, viewer)["histograms"]
    page.goto(viewer.url + OPS)
    _expect_job(page)
    disclosure = page.locator("summary").filter(has_text=PANEL)
    viewer.tab_to(page, disclosure)
    page.keyboard.press("Enter")
    choice = page.get_by_role("combobox", name="Mode and grouping reason")
    viewer.tab_to(page, choice)
    page.keyboard.press("Home")
    expect(page.get_by_text("Pause limit used: 7.25 s", exact=False)).to_be_visible()
    # AM is first; ArrowDown selects the next mode without moving focus into the plot.
    page.keyboard.press("ArrowDown")
    expect(choice).to_be_focused()
    expect(page.get_by_text("Pause limit used: 7.25 s", exact=False)).to_have_count(0)
    viewer.tab_to(page, page.locator("summary").filter(has_text="Pause counts"))
    page.keyboard.press("Enter")
    expect(page.get_by_role("table", name="Pause counts by half-second range")).to_be_visible()
    print("Reached mode selection and the text equivalent using only the keyboard")
