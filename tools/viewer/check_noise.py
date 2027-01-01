"""Hide likely noise in the faint list, show it again, and read why a row is marked."""

import re
from pathlib import Path

import psycopg
from playwright.sync_api import Page, expect

from airsweeper.harvest import evidence
from tests.viewer.data import servers
from tools.viewer.check_edits import activate
from tools.viewer.check_search import prepare, visit
from tools.viewer.run import Viewer

EDITS = True


def viewer_settings(folder: Path, pg: psycopg.Connection) -> str:
    """One channel with a floor of -60 dB. 30 bursts hug the mean of their window and 12 do not."""
    pg.execute("""CREATE TABLE harvest_source(source text PRIMARY KEY,
        recording_id int UNIQUE NOT NULL REFERENCES recording ON DELETE CASCADE,digest text NOT NULL)""")
    evidence.migrate(pg)
    pg.execute(f"GRANT SELECT ON ALL TABLES IN SCHEMA radio TO {servers.READER}")
    pg.execute("""INSERT INTO radio.channel_level
        SELECT id,433920000,12500,'{0}','{60}','{1e-6}','{2}','{9}'
        FROM radio.recording ORDER BY start DESC,id LIMIT 1""")
    pg.execute("""INSERT INTO radio.burst(uid,t,sample_start,freq_hz,recording_id,seconds,
            bandwidth_hz,snr_db,level_db,decoder_id,empty)
        SELECT md5(i::text)::uuid,r.start+i*interval '1 second',i,433920000,r.id,0.01,12500,2,
            CASE WHEN i>30 THEN -52 WHEN i%2=0 THEN -57.6 ELSE -58.3 END,
            (SELECT min(id) FROM radio.decoder),false
        FROM (SELECT * FROM radio.recording ORDER BY start DESC,id LIMIT 1) r,
            generate_series(1,42) i""")
    pg.execute("""UPDATE radio.burst SET occupied_hz=8200,line_hz=450,levels=4,
        detail='{"periodicity":{"transition_hz":4800,"interval_ms":32}}'
        WHERE sample_start=42""")
    return ""


def exercise(page: Page, viewer: Viewer, keys: bool) -> None:
    prepare(viewer)
    visit(page, viewer, "#/unknown")
    press = activate(page, viewer, keys)
    rows = page.locator(".unknown-table tbody tr")
    marks = rows.get_by_text("Likely noise", exact=True)

    def follow(name: str) -> None:
        press(page.get_by_role("link", name=name, exact=True))

    follow("Faint energy")
    expect(page.get_by_text("30 rows hidden on this page as likely noise")).to_be_visible()
    expect(page.get_by_text("Hourly totals in the API still count them")).to_be_visible()
    expect(rows).to_have_count(12)
    expect(marks).to_have_count(0)

    follow("Show likely noise")
    expect(rows).to_have_count(42)
    expect(marks).to_have_count(30)
    assert "noise=1" in page.url
    # The choice is in the address, so it survives a reload, another tab and a filter.
    page.reload()
    expect(marks).to_have_count(30)
    follow("Clear signals")
    expect(page.get_by_text("Likely noise")).to_have_count(0)
    follow("Faint energy")
    expect(marks).to_have_count(30)
    press(page.locator(".unknown-filters > summary"))
    press(page.get_by_role("button", name="Filter", exact=True))
    expect(marks).to_have_count(30)

    follow("Hide likely noise")
    expect(rows).to_have_count(12)
    assert "noise" not in page.url
    page.go_back()
    expect(marks).to_have_count(30)
    # Seconds 30 and 29 are the newest marked rows, above and below their window.
    above, below = rows.nth(12), rows.nth(13)
    press(above.locator("summary"))
    expect(above).to_contain_text("It lasts 10 ms and is 0.4 dB above the average")
    expect(above).to_contain_text("only 2.0 dB over the noise")
    press(below.locator("summary"))
    expect(below).to_contain_text("0.3 dB below the average")
    for width in (1440, 1920):
        page.set_viewport_size({"width": width, "height": 1000})
        available, needed = page.locator(".unknown-table").evaluate(
            "t => [t.clientWidth, t.scrollWidth]"
        )
        assert needed <= available, (width, needed, available)

    press(page.locator(".unknown-filters > summary"))
    page.get_by_label("Min occupied width (Hz)").fill("8000")
    page.get_by_label("Max occupied width (Hz)").fill("9000")
    page.get_by_label("Max spectral line spacing (Hz)").fill("450")
    page.get_by_label("Amplitude levels").fill("4")
    page.get_by_label("Measured periodicity").select_option("1")
    press(page.get_by_role("button", name="Filter", exact=True))
    expect(rows).to_have_count(1)
    expect(rows.first).to_contain_text("Occupied width: 8.20 kHz")
    expect(rows.first).to_contain_text("Spectral line spacing: 450 Hz")
    expect(rows.first).to_contain_text("Amplitude levels: 4")
    expect(rows.first).to_contain_text("Periodicity: transition 4800 Hz, interval 32 ms")
    expect(rows.first.get_by_role("cell", name="2.0", exact=True)).to_be_visible()
    hearing = rows.first.get_by_role("button", name="Open details for", exact=False)
    press(hearing)
    panel = page.locator("#panel")
    expect(panel.get_by_role("heading")).to_contain_text("Faint energy")
    expect(panel.get_by_text("2.0 dB", exact=True)).to_be_visible()
    expect(panel.get_by_role("link", name="See the signal")).to_have_attribute(
        "href", re.compile(r"^#/workbench\?recording=[0-9a-f]{32}&first=42&samples=\d+")
    )
    page.reload()
    expect(panel.get_by_text("2.0 dB", exact=True)).to_be_visible()
    press(panel.get_by_role("button", name="Close details"))
    expect(hearing).to_be_focused()
    page.get_by_label("Max spectral line spacing (Hz)").fill("449")
    press(page.get_by_role("button", name="Filter", exact=True))
    expect(page.get_by_text("No matches on this page")).to_be_visible()


def check(page: Page, viewer: Viewer) -> None:
    exercise(page, viewer, False)


def keyboard(page: Page, viewer: Viewer) -> None:
    exercise(page, viewer, True)
