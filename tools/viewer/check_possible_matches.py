"""Find the exact calls overlapping invented visits and open individual results."""

import sqlite3
from collections.abc import Callable
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

from playwright.sync_api import Locator, Page, expect

from airsweeper import listen_search, listen_store
from airsweeper.viewer.import_sweep import import_sweep
from tests.test_web_recording_calls import BOUNDS, CENTRE, LAST, START, STORE, make_recording_calls
from tools.viewer.check_player import until
from tools.viewer.check_search import prepare, visit
from tools.viewer.run import Viewer


def repeated_key(viewer: Viewer, hz: int) -> tuple[str, str, str]:
    """Make two calls with the same key, time and frequency in different recordings."""
    # The runner starts from a plain copy. Use the same uniqueness rule as a dedicated
    # replica's hot event table so both items are addressable by their real, repeated UID.
    viewer.pg.execute(
        "DROP INDEX radio.event_uid; CREATE UNIQUE INDEX event_uid ON event(uid,recording_id)"
    )
    source, key, original = viewer.pg.execute(
        """SELECT e.id,e.event_key,r.uid FROM event e JOIN recording r ON r.id=e.recording_id
        WHERE e.kind='call' AND e.freq_hz=%s""",
        (hz,),
    ).fetchone()
    # These are marker calls, with a known lack of playable sound.
    viewer.pg.execute("UPDATE call SET status='no audio' WHERE event_id=%s", (source,))
    duplicate_id, duplicate = viewer.pg.execute(
        """INSERT INTO recording(uid,path,radio,start,seconds,centre_hz,rate)
        VALUES(gen_random_uuid(),'linked-marker','example',%s,2,%s,128000) RETURNING id,uid""",
        (START, hz),
    ).fetchone()
    viewer.pg.execute(
        """WITH added AS (
            INSERT INTO event(t,freq_hz,uid,event_key_bytes,recording_id,decoder_id,
                              protocol_id,kind,checked,seconds)
            SELECT t,freq_hz,uid,event_key_bytes,%(recording)s,decoder_id,
                   protocol_id,kind,checked,seconds FROM event WHERE id=%(source)s RETURNING id
        ) INSERT INTO call(event_id,status,observed_encrypted,observed_available,
                           historical_reason,restricted)
        SELECT added.id,c.status,c.observed_encrypted,c.observed_available,c.historical_reason,c.restricted
        FROM added CROSS JOIN call c WHERE c.event_id=%(source)s""",
        {"recording": duplicate_id, "source": source},
    )
    return key, duplicate.hex, original.hex


def open_call(page: Page, activate: Callable[[], None], key: str, recording: str) -> None:
    with page.expect_response(lambda r: urlsplit(r.url).path == f"/api/v1/items/{key}") as seen:
        activate()
    reply = seen.value.json()
    assert seen.value.ok, reply
    assert (reply.get("kind"), reply.get("key"), reply.get("recording")) == ("call", key, recording)
    expect(page.get_by_role("heading", name="Calls", level=1)).to_be_visible()
    expect(page.get_by_role("list", name="Calls in time order")).to_be_visible()


def call_links(table: Locator) -> Locator:
    rows = table.get_by_role("row").filter(has_text="Possible match")
    links = rows.get_by_role("link")
    assert rows.count() and all(row.get_by_role("link").count() == 1 for row in rows.all()), (
        "Possible matches must offer one call link per row"
    )
    assert all((link.get_attribute("href") or "").startswith("#/calls?") for link in links.all())
    return links


def check(page: Page, viewer: Viewer) -> None:
    prepare(viewer)
    with TemporaryDirectory() as tmp:
        folder = make_recording_calls(Path(tmp))
        # Use whole hertz for the imported visit bounds.
        with closing(sqlite3.connect(folder.catalogue)) as db, db:
            db.execute(
                "UPDATE observation SET low_hz=199999000, high_hz=200001000 WHERE recording=1"
            )
        expected = [
            (START, 199_999_000),
            (LAST, 200_001_000),
            *(("2000-01-02T00:00:00.001000Z", CENTRE + i) for i in range(11)),
        ]
        import_sweep(viewer.pg, folder)
        listen_search.sync(viewer.pg, folder.root / STORE)
    key, duplicate, original = repeated_key(viewer, CENTRE + 1000)
    paths = []
    page.on("request", lambda r: paths.append(r.url))
    visit(page, viewer, f"#/sweep?hz={CENTRE}")
    origin = page.url
    history = page.get_by_role("button", name="History of").first
    choices = page.get_by_role("button", name="Find possible calls")

    def find():
        history.click()
        expect(choices).to_have_count(2)
        visits = page.get_by_role("table", name="Visits when heard")
        expect(visits.get_by_role("link", name="Recording 1")).to_be_visible()
        with page.expect_response(lambda r: "/sweep/possible-calls?" in r.url) as response:
            choices.last.click()
        return response.value.json()

    expect(history).to_be_visible()
    assert not any("possible-calls" in url for url in paths)
    result = find()
    assert result["after"] is None
    # Older callers still get the exact metadata-only reply without opting in to links.
    reply = page.request.get(viewer.url + "api/v1/sweep/possible-calls", params=BOUNDS)
    assert reply.ok
    old_result = reply.json()
    assert set(old_result) == {"calls", "start", "after"}
    assert old_result["after"] is None and len(old_result["calls"]) == len(result["calls"])
    assert all(set(r) == {"t", "freq_hz", "seconds", "type"} for r in old_result["calls"])
    # Include the call in progress and the repeated key.
    expected.extend([("2000-01-01T23:59:59.912344Z", CENTRE), (LAST, CENTRE + 1000)])
    dialog = page.get_by_role("dialog", name="Possible call matches")
    found = dialog.get_by_role("table", name="Possible matches")
    expect(found.get_by_role("cell", name="Possible match", exact=True)).to_have_count(15)
    rows = found.locator("tbody tr").all_inner_texts()
    visible = [
        (cells[1], round(float(cells[2].split()[0]) * 1e6))
        for cells in (row.split("\t") for row in rows)
    ]
    assert visible == sorted(expected, reverse=True), visible
    assert all(row.endswith("\t1.0 s\tam") for row in rows), rows
    assert not any("/items/" in url for url in paths), "Looking for matches must not open calls"
    call_links(found)
    assert all(set(r) == {"t", "freq_hz", "seconds", "type", "item"} for r in result["calls"])
    assert [{k: v for k, v in r.items() if k != "item"} for r in result["calls"]] == old_result[
        "calls"
    ]
    twins = found.get_by_role("row").filter(has_text=LAST).get_by_role("link")
    expect(twins).to_have_count(2)
    for row, recording in enumerate((duplicate, original)):
        open_call(page, twins.nth(row).click, key, recording)
        page.go_back()
        expect(page).to_have_url(origin)
        expect(history).to_be_visible()
        expect(dialog).not_to_be_visible()
        if row == 0:
            find()
    assert not any(
        ".mp3" in url or "/audio/" in url or urlsplit(url).path.endswith("/audio") for url in paths
    )


def keyboard(page: Page, viewer: Viewer) -> None:
    prepare(viewer)
    with TemporaryDirectory() as tmp:
        folder = make_recording_calls(Path(tmp))
        source = folder.root / STORE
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
    key, duplicate, _ = repeated_key(viewer, CENTRE + 100)
    uid = viewer.pg.execute(
        """INSERT INTO radio.recording(uid,path,radio,start,seconds,centre_hz,rate,setup)
        VALUES(gen_random_uuid(),'invented','example',%s,0.125,200000000,128000,
            '{"capture":{"usable_hz":2000}}') RETURNING uid""",
        (START,),
    ).fetchone()[0]
    visit(page, viewer, f"#/recordings?recording={uid.hex}")
    origin = page.url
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
        (START, 100),
        (START, -1000),
        ("2000-01-01T23:59:59.912344Z", 0),
    ]
    assert [tuple(row[k] for k in ("t", "freq_hz", "seconds", "type")) for row in calls] == [
        (t, CENTRE + i, None if i == 100 else 1, "am") for t, i in expected
    ], calls
    expect(dialog.get_by_role("row")).to_have_count(6)
    expect(dialog.get_by_role("cell", name="length unknown")).to_have_count(2)
    expect(dialog.locator("audio")).to_have_count(0)
    previous = dialog.get_by_role("button", name="Previous 50")
    next_page = dialog.get_by_role("button", name="Next 50")
    expect(previous, "The last matches page must focus the surviving pager").to_be_focused()
    page.keyboard.press("Enter")
    expect(dialog.get_by_role("row")).to_have_count(51)
    expect(next_page, "The first matches page must focus the surviving pager").to_be_focused()
    page.keyboard.press("Escape")
    expect(find).to_be_focused()
    open_page()
    viewer.tab_to(page, next_page)
    # Hold the real read so a user can move to Close before the next page arrives.
    with viewer.pg.transaction():
        viewer.pg.execute("SET LOCAL lock_timeout='3s'")
        viewer.pg.execute("LOCK TABLE radio.event IN ACCESS EXCLUSIVE MODE")
        with page.expect_request(lambda r: "/sweep/possible-calls?" in r.url):
            page.keyboard.press("Enter")
        expect(
            dialog.locator(":focus"), "Pending matches must keep focus in the dialog"
        ).to_have_count(1)
        close = dialog.get_by_role("button", name="Close")
        page.keyboard.press("Shift+Tab")
        expect(close).to_be_focused()
    expect(dialog.get_by_role("row")).to_have_count(6)
    expect(close, "A matches reply must not take focus back from Close").to_be_focused()
    call_links(dialog.get_by_role("table", name="Possible matches"))
    twin = dialog.get_by_role("row").filter(has_text="length unknown").first.get_by_role("link")
    viewer.tab_to(page, twin)
    open_call(page, lambda: page.keyboard.press("Enter"), key, duplicate)
    page.evaluate("history.back()")
    expect(page).to_have_url(origin)
    expect(find).to_be_focused()
