"""Review an invented family, leave out the weakest burst, then tag the rest."""

import os
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from typing import cast

import psycopg
from playwright.sync_api import Page, expect

from airsweeper import listen_search, listen_store
from airsweeper.harvest import leases
from airsweeper.viewer import migrate, signal_embedding
from airsweeper.viewer.settings import Settings
from tests.viewer import data
from tests.viewer.data import servers
from tests.viewer.test_edits import World
from tests.viewer.test_media_catalogue import CENTRE, RATE, digest
from tests.viewer.test_signal import Bench, Cut
from tests.viewer.test_unknown import family as make_family
from tests.viewer.test_waveforms import local_tools
from tools.viewer.check_edits import activate
from tools.viewer.check_player import until
from tools.viewer.check_recordings import _job
from tools.viewer.check_search import prepare, visit
from tools.viewer.run import Viewer

EDITS = True
SHAPE = "carrier,constant_envelope,sidebands,noise_like,on_off,ook,fsk,fm,am"


@contextmanager
def viewer_settings(folder: Path, pg: psycopg.Connection) -> Iterator[str]:
    made = make_family(size=52)
    for _, row in made.rows:
        row.update(
            symbol_rate=2400,
            group_id="EX-U52",
            frequency_hz=data.SENSOR + 12500,
            occupied_hz=5800,
            line_hz=2400,
        )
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
    # A real tile pyramid and two measured bursts for the comparison screen.
    with pg.transaction():
        for group in migrate.SCHEMAS:
            migrate.apply(pg, group)
    settings = SimpleNamespace(read_dsn=pg.info.dsn, edit_dsn=pg.info.dsn)
    with TemporaryDirectory(dir=folder) as temp:
        world = World(pg, Path(temp), folder / "viewer.toml", cast(Settings, settings))
        bench = Bench(world, Path(temp) / "sets")
        shape = {"modulation": "ook", "width_hz": 6000, "duration_s": 0.25, "repeat_seconds": 5}
        bench.load(
            ("", "observations", "unknown", CENTRE, 20, shape | {"snr_db": 40}),
            ("", "observations", "unknown", CENTRE, 25, shape | {"snr_db": 50}),
            alone=True,
        )
        bench.write(
            [Cut(20, 0.25, rate=48000), Cut(25, 0.25, rate=48000)],
            info={"recording_uid": digest("recording 1")},
        )
        with ThreadPoolExecutor(1) as pool:
            assert pool.submit(bench.read).result(90)
        yield (
            f"[viewer.roots.clips]\nprefix='/invented/sets'\nfolder='{bench.root}'\n"
            f"[viewer.ml]\nwaveform_directory='{local_tools(Path(temp))}'\n"
        )


def _waterfall(page: Page) -> None:
    page.get_by_role("img", name="Waterfall").first.scroll_into_view_if_needed()
    until(
        page,
        """() => {
        const c = document.querySelector('canvas[aria-label^="Waterfall"]');
        return c && c.width <= 256 && c.getContext('2d').getImageData(0, 0, 1, 1).data[3] === 255;
    }""",
    )


def exercise(page: Page, viewer: Viewer, keys: bool) -> None:
    page.set_viewport_size({"width": 1500, "height": 950})
    prepare(viewer)
    viewer.pg.execute(leases.SCHEMA, prepare=False)
    _job(viewer, 1, "ready")
    viewer.pg.execute(f"GRANT SELECT ON harvest_job TO {servers.READER}")
    visit(page, viewer, "#/unknown")
    press = activate(page, viewer, keys, most=300)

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
    category = page.get_by_role("link", name="DMR 1", exact=True)
    expect(category).to_be_visible()
    press(category)
    expect(category).to_have_attribute("aria-current", "true")
    expect(frequency).to_be_visible()
    expect(steady).to_have_count(0)
    press(page.get_by_role("link", name="Clear signals", exact=True))
    hearing = page.get_by_role("button", name="Open details for", exact=False)
    expect(hearing).to_have_count(1)
    press(hearing)
    panel = page.locator("#panel")
    expect(panel.get_by_role("link", name="See the signal")).to_be_visible()
    assert "view=signals" in page.url and "category=protocol%3Admr" in page.url
    press(panel.get_by_role("button", name="Close details"))
    expect(hearing).to_be_focused()

    visit(page, viewer, "#/unknown?from=2025-10-26T00%3A00%3A00Z")
    expect(page.get_by_label("From (London time)")).to_have_value("2025-10-26T01:00")
    page.get_by_label("Sort groups").select_option("members")
    until(page, "location.hash.includes('sort=members')")
    page.get_by_label("Receiver", exact=True).fill("EX-Receiver")
    page.get_by_label("From (London time)").fill("2025-10-26T06:00")
    page.get_by_label("Before (London time)").fill("2025-10-26T06:01")
    press(page.get_by_role("checkbox", name="Repeating only"))
    press(button("Filter"))
    until(page, "location.hash.includes('repeating=1') && location.hash.includes('sort=members')")
    group = page.locator(".unknown-body .cards li.card")
    expect(group).to_have_count(1)
    expect(group).to_contain_text("52 readings")
    page.reload()
    expect(page.get_by_label("Before (London time)")).to_have_value("2025-10-26T06:01")
    expect(page.get_by_role("checkbox", name="Repeating only")).to_be_checked()
    expect(group).to_have_count(1)
    visit(page, viewer, "#/unknown")

    single = page.get_by_role("listitem").filter(has_text=SHAPE).first
    expect(single).to_be_visible()
    assert SHAPE not in single.inner_text()
    expect(single.get_by_text("Steady strength", exact=False)).to_be_visible()
    press(single.locator("summary"))
    expect(single).to_contain_text("Symbols/sNot measured")
    press(single.get_by_role("link", name=SHAPE))
    expect(page.get_by_label("Modulation", exact=True)).to_have_value(SHAPE)
    expect(single).to_be_visible()
    expect(family()).to_have_count(0)

    # With filters applied before paging, these four matches now fit on the first page.
    page.set_viewport_size({"width": 1440, "height": 900})
    press(page.get_by_role("link", name="Clear signals", exact=True))
    table = page.get_by_role("table")
    expect(table.locator("tbody tr")).to_have_count(4)
    expect(page.get_by_role("link", name="Continue before")).to_have_count(0)
    # The unfiltered page still has a continuation. Long shapes must fit the last column.
    press(page.get_by_role("link", name="Reset", exact=True))
    press(page.get_by_role("link", name="Continue before"))
    expect(table.get_by_text(SHAPE, exact=True).first).to_be_visible()
    available, needed = table.evaluate(
        "t => [t.parentElement.clientWidth, t.parentElement.scrollWidth]"
    )
    assert needed <= available, (needed, available)

    # Supply a synthetic pair in the active space. The separate database integration
    # test builds real vectors from longer cuts with the optional CPU interpreter.
    viewer.pg.execute(
        """INSERT INTO viewer_derived.signal_embedding
            (recording,key,space,set_id,seal,clip_hash,vec)
        SELECT u.recording,u.key,%s,s.id,s.seal,c.sha256,array_fill(0.1::real,ARRAY[132])::vector
        FROM viewer_derived.unknown_signal u JOIN viewer_derived.clip_set s USING(recording)
        JOIN viewer_derived.clip c ON c.set_id=s.id AND c.start=u.t WHERE u.modulation='ook'""",
        ("waveform-v1:" + signal_embedding.MODEL_HASH,),
    )
    visit(page, viewer, "#/unknown?modulation=ook")
    frequency_field = page.get_by_label("Frequency (MHz)")
    expect(page.locator('#unknown-freq_hz option[value="150"]')).to_have_count(1)
    expect(page.locator('#unknown-modulation option[value="ook"]')).to_have_count(1)
    if keys:
        viewer.tab_to(page, frequency_field)
        page.keyboard.insert_text("149.99..150")
    else:
        frequency_field.fill("149.99..150")
    press(button("Filter"))
    until(page, "location.hash.includes('freq_hz=149990000..150000000')")
    expect(page.get_by_role("meter", name="1 to <10 s", exact=True)).to_have_attribute("value", "2")
    expect(page.get_by_text("Middle 50%: 42.5 to 47.5 dB")).to_be_visible()
    expect(page.get_by_text("Peak 50.0 dB", exact=True)).to_be_visible()
    _waterfall(page)
    press(button("Find similar waveforms"))
    expect(page.get_by_text("Similar shapes (unverified)")).to_be_visible()
    shape_link = page.locator('a[href^="#/compare?"]')
    expect(shape_link).to_have_count(1)
    if not keys and (shots := os.getenv("WAVEFORM_SHOTS")):
        page.screenshot(path=Path(shots) / f"waveform-{viewer.theme}.png", full_page=True)
    press(shape_link)
    for side, second in zip("AB", (25, 20), strict=True):
        panel = page.get_by_role("region", name=f"Signal {side}")
        expect(panel.get_by_label("Start sample")).to_have_value(str(second * RATE))
    visit(page, viewer, "#/unknown?modulation=ook")
    press(page.get_by_role("link", name="Clear signals", exact=True))
    pick = page.get_by_role("checkbox", name="Compare")
    expect(pick).to_have_count(2)
    press(pick.last)
    compare = page.get_by_role("link", name="Compare A and B")
    expect(compare).to_have_count(0)
    press(pick.first)
    press(compare)
    for side, second in zip("AB", (20, 25), strict=True):
        panel = page.get_by_role("region", name=f"Signal {side}")
        expect(panel.get_by_label("Start sample")).to_have_value(str(second * RATE))

    # Only one matches this width. Opening it must still show the whole family.
    visit(page, viewer, "#/unknown?occupied_hz=5800..&line_hz=2400")
    group_shape = page.locator(".unknown-body .cards li.card")
    expect(group_shape).to_have_count(1)
    expect(group_shape).to_contain_text("Occupied width: 5.80 kHz")
    expect(group_shape).to_contain_text("Spectral line spacing: 2400 Hz")
    visit(page, viewer, "#/unknown?bandwidth_hz=12000")
    press(page.get_by_role("link", name="Clear signals", exact=True))
    width = page.get_by_role("textbox", name="Width (Hz)", exact=True)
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
        press(pick.first)
        press(pick.nth(1))
        expect(pick.last).to_be_disabled()
        press(pick.nth(1))
        expect(pick.last).to_be_enabled()
        press(pick.nth(2))
        expect(compare).to_be_visible()
        expect(checks.first).to_be_checked()
    else:
        press(page.get_by_text("Filter by frequency, strength or shape", exact=True))
        _waterfall(page)


def check(page: Page, viewer: Viewer) -> None:
    exercise(page, viewer, False)


def keyboard(page: Page, viewer: Viewer) -> None:
    exercise(page, viewer, True)
