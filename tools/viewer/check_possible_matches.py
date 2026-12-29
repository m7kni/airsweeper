"""Compare the old recording search and the viewer on the same invented visits and calls."""

import sqlite3
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

from playwright.sync_api import Page, expect

from airsweeper import listen_search, listen_store
from airsweeper.config import Web
from airsweeper.storage import Folder
from airsweeper.viewer.import_sweep import import_sweep
from tests.test_web_recording_calls import BOUNDS, CENTRE, START, STORE, make_recording_calls
from tools import check_recording_calls as old
from tools.viewer.check_player import until
from tools.viewer.check_search import prepare, visit
from tools.viewer.run import Viewer


def catalogue(page: Page, folder: Folder) -> list[tuple[str, int]]:
    browser = page.context.browser
    assert browser
    with old.serve(folder, Web(conversation_database=STORE)) as url, browser.new_page() as legacy:
        legacy.goto(url + "#/signal/1")
        first = old.query(legacy, old.visit(legacy, "second-visit").click, BOUNDS)
        expect(legacy.locator(".call-row")).to_have_count(12)
        older = legacy.get_by_role("button", name="Older")
        last = old.query(legacy, older.click, {**BOUNDS, "offset": "12"})
        expect(legacy.locator(".call-row")).to_have_count(1)
        return sorted(
            (p["utc"], p["hz"])
            for result in (first, last)
            for item in result["items"]
            for p in item["parts"]
        )


def check(page: Page, viewer: Viewer) -> None:
    prepare(viewer)
    with TemporaryDirectory() as tmp:
        folder = make_recording_calls(Path(tmp))
        # Use whole hertz for the snapshot's integer width. Both applications read these edges.
        with closing(sqlite3.connect(folder.catalogue)) as db, db:
            db.execute(
                "UPDATE observation SET low_hz=199999000, high_hz=200001000 WHERE recording=1"
            )
        expected = catalogue(page, folder)
        import_sweep(viewer.pg, folder)
        listen_search.sync(viewer.pg, (folder.root / STORE).with_name("source.db"))
    paths = []
    page.on("request", lambda r: paths.append(r.url))
    visit(page, viewer, "#/sweep")
    page.get_by_role("button", name="History of").first.click()
    choices = page.get_by_role("button", name="Find possible calls")
    expect(choices).to_have_count(2)
    visits = page.get_by_role("table", name="Visits when heard")
    expect(visits.get_by_role("link", name="Recording 1")).to_be_visible()
    assert not any("possible-calls" in url for url in paths)
    with page.expect_response(lambda r: "/sweep/possible-calls?" in r.url) as response:
        choices.last.click()
    result = response.value.json()
    assert result["after"] is None
    assert all(set(r) == {"t", "freq_hz", "seconds", "type"} for r in result["calls"])
    # The old search uses start times only. The earlier one-second call is still in progress.
    expected.append(("2000-01-01T23:59:59.912344Z", CENTRE))
    found = page.get_by_role("table", name="Possible matches")
    expect(found.get_by_role("cell", name="Possible match", exact=True)).to_have_count(14)
    rows = found.locator("tbody tr").all_inner_texts()
    visible = [
        (cells[1], round(float(cells[2].split()[0]) * 1e6))
        for cells in (row.split("\t") for row in rows)
    ]
    assert visible == sorted(expected, reverse=True), visible
    assert all(row.endswith("\t1.0 s\tam") for row in rows), rows
    assert not any(".mp3" in url or "/audio/" in url for url in paths)


def keyboard(page: Page, viewer: Viewer) -> None:
    prepare(viewer)
    with TemporaryDirectory() as tmp:
        folder = make_recording_calls(Path(tmp))
        source = (folder.root / STORE).with_name("source.db")
        earlier = "2000-01-01T23:59:58.912345Z"
        # Add a tie across the page boundary, one touching call and two unknown lengths.
        with listen_store.run(source, {}) as (db, run):
            listen_store.write(
                db,
                run,
                source.parent,
                [
                    (
                        "calls",
                        {
                            "mode": "am",
                            "frequency_hz": CENTRE + i,
                            "utc": stamp,
                            "seconds": 1,
                            "recording": "independent-marker",
                            "source": f"extra-{i}",
                        },
                    )
                    for i, stamp in [
                        *((i, START) for i in range(100, 140)),
                        (140, earlier),
                        (141, earlier),
                    ]
                ],
            )
        listen_search.sync(viewer.pg, source)
    viewer.pg.execute("UPDATE radio.event SET seconds=NULL WHERE freq_hz IN (200000100,200000141)")
    uid = viewer.pg.execute(
        """INSERT INTO radio.recording(uid,path,radio,start,seconds,centre_hz,rate,setup)
        VALUES(gen_random_uuid(),'invented','example',%s,0.125,200000000,128000,
            '{"capture":{"usable_hz":2000}}') RETURNING uid""",
        (START,),
    ).fetchone()[0]
    visit(page, viewer, f"#/recordings?recording={uid.hex}")
    find = page.get_by_role("button", name="Find possible calls")
    expect(find).to_be_visible()
    viewer.tab_to(page, find)

    def open_page():
        with page.expect_response(lambda r: "/sweep/possible-calls?" in r.url) as response:
            page.keyboard.press("Enter")
        until(page, "() => !!document.querySelector('dialog table')")
        return response.value.json()

    first = open_page()
    dialog = page.get_by_role("dialog", name="Possible call matches")
    expect(dialog.get_by_role("row")).to_have_count(51)
    assert first["after"] is not None and len(first["calls"]) == 50
    # A new matching call sorts after the boundary. Removing an already displayed
    # call must not move the next page, nor should the new import join this list.
    viewer.pg.execute(
        """INSERT INTO radio.event(t,freq_hz,uid,event_key_bytes,recording_id,decoder_id,
                                   protocol_id,kind,checked,seconds)
        SELECT t,200000099,gen_random_uuid(),decode(repeat('23',32),'hex'),recording_id,
               decoder_id,protocol_id,kind,checked,seconds
        FROM radio.event WHERE freq_hz=200000139"""
    )
    viewer.pg.execute("DELETE FROM radio.event WHERE freq_hz=200000139")
    viewer.tab_to(page, dialog.get_by_role("button", name="Next 50"))
    last = open_page()
    assert last["after"] is None
    calls = first["calls"] + last["calls"]
    expected = [
        ("2000-01-02T00:00:00.037344Z", 1000),
        *(("2000-01-02T00:00:00.001000Z", i) for i in reversed(range(11))),
        *((START, i) for i in reversed(range(100, 140))),
        (START, -1000),
        ("2000-01-01T23:59:59.912344Z", 0),
    ]
    assert calls == [
        {"t": t, "freq_hz": CENTRE + i, "seconds": None if i == 100 else 1, "type": "am"}
        for t, i in expected
    ], calls
    expect(dialog.get_by_role("row")).to_have_count(5)
    expect(dialog.get_by_role("cell", name="length unknown")).to_be_visible()
    expect(dialog.locator("audio, a")).to_have_count(0)
    viewer.tab_to(page, dialog.get_by_role("button", name="Previous 50"))
    page.keyboard.press("Enter")
    expect(dialog.get_by_role("row")).to_have_count(51)
