"""Review an invented family, leave out the weakest burst, then tag the rest."""

from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory

import psycopg
from playwright.sync_api import Page, expect

from airsweeper import listen_search, listen_store
from airsweeper.harvest import leases
from tests.viewer import data
from tests.viewer.data import servers
from tests.viewer.test_unknown import family as make_family
from tools.viewer.check_edits import activate
from tools.viewer.check_recordings import _job
from tools.viewer.check_search import prepare, visit
from tools.viewer.run import Viewer

EDITS = True
SHAPE = "carrier,constant_envelope,sidebands,noise_like,on_off,ook,fsk,fm,am"


def viewer_settings(folder: Path, pg: psycopg.Connection) -> str:
    made = make_family(size=52)
    for _, row in made.rows:
        row.update(symbol_rate=2400, group_id="EX-U52", frequency_hz=data.SENSOR + 12500)
    with TemporaryDirectory() as work:
        path = Path(work) / "group.db"
        with listen_store.run(path, {}) as (db, run):
            listen_store.insert(db, run, data.AUDIO, made.rows, made.source)
        listen_search.sync(pg, path)
    pg.execute(
        "UPDATE radio.signal_shape SET modulation=%s WHERE modulation='fsk' AND symbol_rate IS NULL",
        (SHAPE,),
    )
    made = data.Recording(
        "coincident", "EX-Coincident", datetime(2025, 10, 26, 6, tzinfo=UTC), data.TRUNKED
    )
    made.add("observations", "unknown", 10, 2, width_hz=12000, duration_s=0.25, snr_db=24)
    made.heard("dmr", 10, channel=2, width_hz=12500, duration_s=0.25, decoded={"type": "control"})
    for second in range(0, 3600, 60):  # never stops, at a harmonic of a common clock
        made.add(
            "observations",
            "unknown",
            second,
            frequency_hz=270_000_000,
            width_hz=2000,
            duration_s=60,
            snr_db=20,
            timing="energy",
            modulation="carrier",
        )
    path = folder / "coincident.db"
    with listen_store.run(path, {}) as (db, run):
        listen_store.insert(db, run, data.AUDIO, made.rows, made.source)
    listen_search.sync(pg, path)
    return ""


def exercise(page: Page, viewer: Viewer, keys: bool) -> None:
    page.set_viewport_size({"width": 1500, "height": 950})
    prepare(viewer)
    viewer.pg.execute(leases.SCHEMA, prepare=False)
    _job(viewer, 1, "ready")
    viewer.pg.execute(f"GRANT SELECT ON harvest_job TO {servers.READER}")
    visit(page, viewer, "#/unknown")
    press = activate(page, viewer, keys)

    def button(label: str):
        return page.get_by_role("button", name=label, exact=True)

    def family():
        return page.get_by_role("listitem").filter(has_text="Symbols/s1200").get_by_role("link")

    [(recording, key)] = viewer.pg.execute("""SELECT r.uid,e.event_key FROM radio.event e
        JOIN radio.recording r ON r.id=e.recording_id
        WHERE r.radio='EX-Coincident' AND e.checked='passed'""").fetchall()
    match = page.get_by_role("link", name="At the same time and place as a checked DMR signal")
    frequency = page.get_by_text("450.025 MHz", exact=True)
    steady = page.get_by_text("Steady line, no data. It fits a 27 MHz clock", exact=True)
    expect(page.get_by_text("61 explained across all clear signals")).to_be_visible()
    expect(page.get_by_text("Steady line, no data 60", exact=False)).to_be_visible()
    expect(steady).to_have_count(0)
    refresh = button("Refresh")
    with page.expect_response(lambda response: "/api/v1/unknown?" in response.url):
        press(refresh)
    expect(refresh).to_be_focused()
    expect(frequency).to_have_count(0)
    press(page.get_by_role("link", name="Show explained"))
    expect(frequency).to_be_visible()
    expect(steady.first).to_be_visible()
    expect(steady.first.get_by_role("link")).to_have_count(0)  # no signal to open
    expect(match).to_have_attribute("href", f"#/workbench?recording={recording.hex}&key={key}")
    press(page.get_by_role("link", name="Hide explained"))
    expect(frequency).to_have_count(0)
    expect(steady).to_have_count(0)

    single = page.get_by_role("listitem").filter(has_text=SHAPE).first
    expect(single).to_be_visible()
    assert SHAPE not in single.inner_text()
    expect(single.get_by_text("Steady strength", exact=False)).to_be_visible()
    press(single.locator("summary"))
    expect(single).to_contain_text("Symbols/sNot measured")
    press(single.get_by_role("link", name=SHAPE))
    expect(page.get_by_role("textbox", name="Modulation")).to_have_value(SHAPE)
    expect(single).to_be_visible()
    expect(family()).to_have_count(0)

    # The long shape is on the next page. It must not push the last column off screen.
    page.set_viewport_size({"width": 1440, "height": 900})
    press(page.get_by_role("link", name="Clear signals", exact=True))
    press(page.get_by_role("link", name="Continue before"))
    table = page.get_by_role("table")
    expect(table.get_by_text(SHAPE, exact=True).first).to_be_visible()
    available, needed = table.evaluate(
        "t => [t.parentElement.clientWidth, t.parentElement.scrollWidth]"
    )
    assert needed <= available, (needed, available)

    # Only one matches this width. Opening it must still show the whole family.
    visit(page, viewer, "#/unknown?bandwidth_hz=12000")
    press(page.get_by_role("link", name="Clear signals", exact=True))
    width = page.get_by_role("textbox", name="Width (Hz)")
    expect(width).to_have_value("12000")
    press(page.get_by_role("link", name="Groups", exact=True))
    press(page.get_by_role("listitem").filter(has_text="Symbols/s2400").get_by_role("link"))
    checks = page.get_by_role("checkbox", name="Keep")
    expect(checks).to_have_count(50)
    expect(page.locator("tbody tr")).to_have_count(50)
    press(checks.first)
    press(button("Next members"))
    expect(button("Previous members")).to_be_focused()
    expect(checks).to_have_count(2)
    press(checks.last)
    page.reload()
    expect(checks).to_have_count(2)
    expect(checks.last).not_to_be_checked()
    press(page.locator(".unknown-body").get_by_role("link", name="Membership changes"))
    expect(page.get_by_role("link", name="Back to group")).to_be_visible()
    page.go_back()
    expect(checks).to_have_count(2)
    expect(checks.last).not_to_be_checked()
    press(button("Previous members"))
    expect(button("Next members")).to_be_focused()
    expect(checks.first).not_to_be_checked()
    press(button("Tag once"))
    expect(page.get_by_role("dialog")).to_contain_text("Tag 50 from")
    # A reload moves a member while the preview is open.
    viewer.pg.execute("""UPDATE viewer_derived.unknown_signal SET family=gen_random_uuid()
        WHERE key=(SELECT key FROM viewer_derived.unknown_signal WHERE symbol_rate=2400 ORDER BY t LIMIT 1)""")
    page.keyboard.insert_text("Stale")
    page.keyboard.press("Enter")
    expect(button("Review current members")).to_be_visible()
    assert not viewer.pg.execute("SELECT FROM viewer.item_tag WHERE name='Stale'").fetchall()
    press(page.get_by_role("link", name="All groups"))
    expect(width).to_have_value("12000")
    visit(page, viewer, "#/unknown")
    press(family())
    expect(checks).to_have_count(9)
    group = page.url
    press(checks.last)
    press(button("Split omitted"))
    preview = page.get_by_role("dialog")
    expect(preview).to_contain_text("Split 1 from")
    press(button("Save"))
    expect(checks).to_have_count(1)
    press(page.get_by_role("link", name="Merge listed members"))
    target = (
        page.get_by_role("listitem")
        .filter(has_text="Symbols/s1200")
        .get_by_role("button", name="Merge here")
    )
    press(target)
    expect(preview).to_contain_text("Merge 1 from")
    press(button("Save"))
    expect(checks).to_have_count(9)
    page.keyboard.press("u")
    expect(button("Tag once")).to_have_count(0)
    press(button("Review current members"))
    expect(checks).to_have_count(8)
    page.keyboard.press("u")
    press(button("Review current members"))
    expect(checks).to_have_count(9)
    press(checks.last)
    press(button("Tag once"))
    expect(preview).to_contain_text("Tag 8 from")
    page.keyboard.insert_text("Example family")
    page.keyboard.press("Enter")
    expect(preview).to_have_count(0)
    tagged = viewer.pg.execute("""SELECT e.snr_db FROM viewer.item_tag u JOIN radio.recording r ON r.uid=u.recording
        JOIN radio.event e ON e.recording_id=r.id AND e.event_key=u.key WHERE u.name='Example family' ORDER BY 1""").fetchall()
    assert tagged == [(n,) for n in range(8, 30, 3)], tagged
    press(page.get_by_role("link", name="Make a rule", exact=True))
    expect(page.get_by_role("textbox", name="Rule name")).to_be_visible()
    assert "type=unknown" in page.url and "modulation=fsk" in page.url
    visit(page, viewer, "#/unknown")
    expect(family()).to_be_visible()
    if keys:
        press(family())
        expect(checks).to_have_count(9)
        assert page.url == group


def check(page: Page, viewer: Viewer) -> None:
    exercise(page, viewer, False)


def keyboard(page: Page, viewer: Viewer) -> None:
    exercise(page, viewer, True)
