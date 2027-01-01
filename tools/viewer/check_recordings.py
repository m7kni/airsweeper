"""Last night on Home, and the Recordings page, with a failed decoder and a late import."""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime
from importlib.resources import files

from playwright.sync_api import Locator, Page, expect
from psycopg.types.json import Jsonb

from airsweeper.harvest import evidence, leases
from tests.viewer import data
from tests.viewer.data import servers
from tools.viewer.check_player import until
from tools.viewer.run import Viewer

PLAN = "ab" * 32
HOME = "#/home?night=2025-10-25"
NIGHT = "from=2025-10-25T17:00:00Z&to=2025-10-26T08:00:00Z"


def _uid(name: str) -> str:
    [one] = [recording for recording in data.recordings() if recording.name == name]
    return one.source["uid"][:32]


def _job(viewer: Viewer, number: int, state: str, name: str = "", **more: str) -> None:
    """Add a job to the queue. More columns are given as SQL."""
    viewer.pg.execute(
        "INSERT INTO harvest_plan(plan) VALUES(%s) ON CONFLICT(plan) DO NOTHING", (PLAN,)
    )
    viewer.pg.execute(
        f"""INSERT INTO harvest_job(plan,ordinal,cost,memory_mib,threads,seconds,attempt,heartbeat,node,
            state{"".join("," + column for column in more)})
        VALUES(%s,%s,1,1,1,1800,2,now()-interval '3 hours','ex-node',%s{"".join("," + v for v in more.values())})""",
        (PLAN, number, state),
    )
    if name:
        source = hashlib.sha256(f"recording:{PLAN}:{number}".encode()).hexdigest()
        viewer.pg.execute(
            "INSERT INTO harvest_source SELECT %s,id,'example',2 FROM recording WHERE uid=%s",
            (source, _uid(name)),
        )


def _prepare(viewer: Viewer) -> None:
    """A shared harvest in which one decoder failed and one recording was not imported yet."""
    pg = viewer.pg
    pg.execute(leases.SCHEMA, prepare=False)
    pg.execute("""CREATE TABLE harvest_source(source text PRIMARY KEY,
        recording_id int UNIQUE NOT NULL REFERENCES recording ON DELETE CASCADE,digest text NOT NULL)""")
    evidence.migrate(pg)
    for (number,) in pg.execute("SELECT id FROM recording").fetchall():
        evidence._summarise(pg, number)
    done = {"digest": "'example'", "loaded": "now()"}
    for number, name in enumerate(("evening", "overlap", "clock-change", "morning"), 1):
        _job(viewer, number, "done", name, **done)
    _job(viewer, 5, "error", "trunk", error="'WorkerExit'")
    _job(viewer, 6, "done", "late", digest="'example'")
    _job(viewer, 7, "running", expires="now()-interval '1 hour'")
    _job(viewer, 8, "ready")
    # One receiver was meant to start at 21:00 UTC, an hour before it did, and then to be idle.
    pg.execute("CREATE SCHEMA viewer_derived")
    folder = files("airsweeper.viewer").joinpath("sql", "derived")
    with pg.transaction():
        pg.execute("SET LOCAL search_path=viewer_derived")
        pg.execute(folder.joinpath("0018_plans.sql").read_bytes(), prepare=False)
    pg.execute(
        """INSERT INTO viewer_derived.plan VALUES
        ('EX-Receiver-1','2025-10-25T21:00Z','2025-10-25T23:00Z',149000000,151000000),
        ('EX-Receiver-1','2025-10-26T02:00Z','2025-10-26T02:30Z',NULL,NULL)"""
    )
    # A recording in which a decoder searched every minute and found nothing.
    pg.execute(
        """WITH r AS (INSERT INTO recording(uid,path,radio,start,seconds,centre_hz,rate)
            VALUES(%s,'/invented/quiet','EX-Receiver-2','2025-10-26T05:00Z',600,150000000,2400000) RETURNING id),
        d AS (INSERT INTO decoder(name,version) VALUES('example-quiet','1') RETURNING id),
        w AS (INSERT INTO reading SELECT r.id,150000000,12500,d.id,1,NULL,0 FROM r,d RETURNING *)
        SELECT id FROM w,r""",
        ("0" * 31 + "1",),
    )
    pg.execute("""INSERT INTO reading_minute(recording_id,freq_hz,width_hz,decoder_id,minute,state)
        SELECT recording_id,freq_hz,width_hz,decoder_id,m,'empty' FROM reading,generate_series(0,9) m""")
    for schema in ("radio", "viewer_derived"):
        pg.execute(f"GRANT USAGE ON SCHEMA {schema} TO {servers.READER}")
        pg.execute(f"GRANT SELECT ON ALL TABLES IN SCHEMA {schema} TO {servers.READER}")


def _card(page: Page, title: str) -> Locator:
    return page.locator("section.card").filter(
        has=page.get_by_role("heading", name=title, exact=True)
    )


def _number(viewer: Viewer, kind: str) -> str:
    [(number,)] = viewer.pg.execute(
        """SELECT count(*) FROM event WHERE kind=%s
        AND t>='2025-10-25T17:00Z' AND t<'2025-10-26T08:00Z'""",
        (kind,),
    )
    return f"{number:,}"


def _edges(page: Page, viewer: Viewer) -> None:
    """Only the part of a recording that lies in the night counts. This night has 14 hours."""
    for name, start, seconds in (
        ("2", "2025-10-20T16:00Z", 16 * 3600),  # an hour too long on both sides
        ("3", "2025-10-20T16:30Z", 1800),  # it ends as the night begins
        ("4", "2025-10-22T16:00Z", 5400),
        ("5", "2025-10-23T06:30Z", 7200),
    ):
        viewer.pg.execute(
            """INSERT INTO recording(uid,path,radio,start,seconds,centre_hz,rate)
            VALUES(%s,%s,'EX-Receiver-1',%s,%s,150000000,2400000)""",
            ("0" * 31 + name, "/invented/" + name, start, seconds),
        )
    for day, words in (
        ("2025-10-20", "1 recording, 14 h 0 min covered."),
        ("2025-10-22", "2 recordings, 1 h 0 min covered."),
    ):
        page.goto(viewer.url + "#/home?night=" + day)
        expect(page.get_by_text(words)).to_be_visible()


def _first_night(page: Page, viewer: Viewer) -> None:
    """Hold the lookup before sending it, then let the real API choose the night."""
    page.goto(viewer.url + HOME)
    expect(_card(page, "The night of Sat 25 Oct 2025")).to_contain_text("recordings")
    page.evaluate("""() => {
        const real = window.fetch;
        const held = new Promise(resolve => { window.releaseNight = resolve; });
        window.nightRequests = 0;
        window.fetch = async (url, options) => {
            const {pathname, searchParams} = new URL(url, location.href);
            if (pathname === '/api/v1/recordings/latest-night' ||
                (pathname === '/api/v1/recordings' && searchParams.get('limit') === '1' &&
                 (searchParams.has('from') || searchParams.has('to')))) {
                window.nightRequests++;
                await held;
            }
            return real(url, options);
        };
        window.restoreFetch = () => { window.fetch = real; };
    }""")
    page.goto(viewer.url + "#/home")
    try:
        until(page, "window.nightRequests > 0")
        pending = (
            page.locator("main").get_by_role("status").filter(has_text="Finding the latest night")
        )
        assert pending.is_visible(), "Home did not show a loading skeleton during the night lookup"
        page.evaluate("window.releaseNight()")
        expect(_card(page, "The night of Sat 25 Oct 2025")).to_contain_text("recordings")
        expect(pending).to_have_count(0)
        assert page.evaluate("window.nightRequests") == 1, "Home used more than one night lookup"
    finally:
        page.evaluate("() => { window.releaseNight(); window.restoreFetch(); }")


def _newest_night(page: Page, viewer: Viewer) -> None:
    """Home opens where there is something to see. The invented recordings are older than last night."""
    page.clock.set_fixed_time(datetime(2026, 2, 1, 12, tzinfo=UTC))
    _first_night(page, viewer)
    expect(page.get_by_text("Nothing was recorded last night.")).to_be_visible()
    page.get_by_role("link", name="Later night").click()
    expect(_card(page, "The night of Sun 26 Oct 2025")).to_be_visible()
    expect(page.get_by_text("Nothing was recorded last night.")).to_have_count(0)
    viewer.pg.execute(  # by day, two days in a row: it belongs to no night
        """INSERT INTO recording(uid,path,radio,start,seconds,centre_hz,rate)
        SELECT lpad(n::text,32,'0')::uuid,'/invented/day'||n,'EX-Receiver-1',
            '2025-10-20T12:00Z'::timestamptz+n*interval '1 day',600,150000000,2400000
        FROM generate_series(7,8) n"""
    )
    page.goto(viewer.url + "#/recordings")
    page.goto(viewer.url + "#/home")
    expect(_card(page, "The night of Sat 25 Oct 2025")).to_be_visible()
    viewer.pg.execute(  # it began before one of those, and went on into the night
        """INSERT INTO recording(uid,path,radio,start,seconds,centre_hz,rate)
        VALUES(%s,'/invented/long','EX-Receiver-2','2025-10-28T09:00Z',36000,150000000,2400000)""",
        ("0" * 31 + "9",),
    )
    page.goto(viewer.url + "#/recordings")
    page.goto(viewer.url + "#/home")
    expect(_card(page, "The night of Tue 28 Oct 2025")).to_be_visible()
    viewer.pg.execute(  # three nights in one, of which the newest counts
        """INSERT INTO recording(uid,path,radio,start,seconds,centre_hz,rate)
        VALUES(%s,'/invented/nights','EX-Receiver-2','2025-11-03T20:00Z',216000,150000000,2400000)""",
        ("0" * 31 + "a",),
    )
    page.goto(viewer.url + "#/recordings")
    page.goto(viewer.url + "#/home")
    expect(_card(page, "The night of Wed 5 Nov 2025")).to_be_visible()
    viewer.pg.execute(
        """INSERT INTO recording(uid,path,radio,start,seconds,centre_hz,rate)
        VALUES(%s,'/invented/now','EX-Receiver-1','2026-01-31T23:00Z',600,150000000,2400000)""",
        ("0" * 31 + "6",),
    )
    page.goto(viewer.url + "#/recordings")
    page.goto(viewer.url + "#/home")
    expect(_card(page, "Last night")).to_contain_text("1 recording")
    expect(page.get_by_text("Nothing was recorded last night.")).to_have_count(0)
    # Nothing was recorded until much later. Keep the last night, with a link to the archive.
    page.clock.set_fixed_time(datetime(2025, 10, 19, 12, tzinfo=UTC))
    page.goto(viewer.url + "#/recordings")
    page.goto(viewer.url + "#/home")
    expect(_card(page, "Last night")).to_contain_text("No recording is known for this night.")
    expect(page.get_by_text("The newest one started")).to_be_visible()


def _no_schedule(page: Page, viewer: Viewer) -> None:
    """The Planned column needs a schedule. Without one, the page says so once."""
    page.goto(viewer.url + "#/recordings?" + NIGHT)
    table = page.get_by_role("table", name="Recordings", exact=True)
    planned = table.get_by_role("columnheader", name="Planned")
    expect(planned).to_have_count(1)
    viewer.pg.execute("DELETE FROM viewer_derived.plan")
    page.reload()
    expect(page.locator(".tl-gap.unknown")).not_to_have_count(0)
    expect(table).to_be_visible()
    expect(planned).to_have_count(0)
    page.get_by_text("gaps and overlaps as a table").click()
    expect(page.get_by_text("schedule unknown")).to_have_count(1)


def dropped_samples(page: Page, viewer: Viewer) -> None:
    """Show the recorder's count, distinguishing zero from an older recording with no count."""
    for name, dropped, words in (
        ("overlap", 0, "0"),
        ("morning", None, "Not known"),
        ("evening", 2400, "2,400"),
    ):
        uid = _uid(name)
        viewer.pg.execute(
            "UPDATE recording SET setup=setup || %s WHERE uid=%s",
            (Jsonb({"capture": {} if dropped is None else {"dropped": dropped}}), uid),
        )
        reply = page.request.get(f"{viewer.url}api/v1/recordings/{uid}")
        assert reply.ok and reply.json()["settings"]["dropped"] == dropped
        page.goto(f"{viewer.url}#/recordings?recording={uid}")
        settings = _card(page, "Settings")
        row = settings.locator("dt", has_text="Dropped samples").locator("+ dd")
        settings.get_by_role("heading", name="Settings").wait_for()
        assert row.is_visible(), "Recordings did not show dropped samples"
        expect(row).to_have_text(words)


def _telemetry(page: Page, viewer: Viewer, keyboard_only: bool) -> None:
    uid = "0" * 31 + "1"
    pg = viewer.pg
    with pg.transaction():
        pg.execute("SET LOCAL search_path=viewer_derived")
        schema = files("airsweeper.viewer").joinpath("sql", "derived", "0026_media.sql")
        pg.execute(schema.read_bytes(), prepare=False)
        pg.execute(f"GRANT SELECT ON ALL TABLES IN SCHEMA viewer_derived TO {servers.READER}")
    pg.execute("""UPDATE reading_minute SET state='found',passed=7,failed=1,checked_words=32,
        frames=8,peak_db=-40 WHERE minute=0""")
    pg.execute("UPDATE reading_minute SET state='skipped' WHERE minute=1")
    pg.execute(
        """INSERT INTO metadata_range SELECT id,centre_hz,12500,rate::bigint*2,rate::bigint*4
        FROM recording WHERE uid=%s""",
        (uid,),
    )
    pg.execute(
        """INSERT INTO channel_level SELECT id,centre_hz,12500,ARRAY[2,8],ARRAY[4,10],
        ARRAY[0.01,0.001],ARRAY[3,5],ARRAY[6,10] FROM recording WHERE uid=%s""",
        (uid,),
    )
    pg.execute(
        """WITH s AS (INSERT INTO viewer_derived.clip_set
        (recording,plan,ordinal,published,attempt,clips,state) VALUES (%s,'invented',1,true,1,0,'available')
        RETURNING id) INSERT INTO viewer_derived.clip_skip (set_id,kind,protocol,freq_hz,detail,short,items)
        SELECT id,'call','example',150000000,'invented','weak',9 FROM s""",
        (uid,),
    )

    def follow(link: Locator) -> None:
        if keyboard_only:
            viewer.tab_to(page, link)
            page.keyboard.press("Enter")
        else:
            link.click()

    page.goto(viewer.url + "#/recordings")
    table = page.get_by_role("table", name="Recordings", exact=True)
    row = table.get_by_role("row").filter(
        has=page.locator(f'a[href="#/recordings?recording={uid}"]')
    )
    expect(row).to_contain_text("Weak 9")
    expect(row).to_contain_text("Published")
    expect(_card(page, "Archive media health")).to_contain_text("Missing clips")
    follow(page.get_by_role("link", name="Decoder health"))
    health = page.get_by_role("table", name="Decoder health")
    expect(health).to_contain_text("12.50%")
    expect(page.get_by_role("link", name="Next measurement page")).to_have_count(0)
    follow(health.get_by_role("link", name="0:00 to 1:00"))
    expect(page.get_by_role("table", name="Decoders")).to_contain_text("0:00 to 1:00")
    expect(_card(page, "Media coverage")).to_contain_text("Weak 9")
    follow(page.get_by_role("link", name="See its spectrum"))
    band = page.get_by_role("group", name="Waterfall", exact=True).locator("svg rect")
    expect(band).to_have_count(1)
    assert band.evaluate("el => el.getBBox().width > 0 && el.getBBox().height > 0")
    expect(page.get_by_text("1 metadata-only range shaded", exact=False)).to_be_visible()
    expect(page.get_by_role("img", name="Channel noise, mean and peak over time")).to_be_visible()
    window = page.get_by_role("slider", name="Measured window")
    expect(window).to_have_attribute(
        "aria-valuetext", "2 s to 4 s · Noise -20.0 dBFS · Mean -17.0 dBFS · Peak -14.0 dBFS"
    )
    if keyboard_only:
        viewer.tab_to(page, window)
        page.keyboard.press("End")
    else:
        window.fill("1")
    expect(window).to_have_attribute(
        "aria-valuetext", "8 s to 10 s · Noise -30.0 dBFS · Mean -25.0 dBFS · Peak -20.0 dBFS"
    )
    with (
        page.expect_response(lambda r: f"/{uid}/metadata-ranges?" in r.url) as ranges,
        page.expect_response(lambda r: f"/{uid}/channel-levels?" in r.url) as levels,
    ):
        follow(page.get_by_role("button", name="Zoom in", exact=True))
    assert ranges.value.json()["ranges"] == [] and levels.value.json()["channels"] == []
    expect(band).to_have_count(0)
    expect(window).to_be_hidden()

    # The same recording crosses the page boundary, so even its final page is partial.
    pg.execute(
        """WITH channels AS (
            INSERT INTO reading(recording_id,freq_hz,width_hz,decoder_id,generation,refused)
            SELECT w.recording_id,w.freq_hz+n,w.width_hz,w.decoder_id,w.generation,0
            FROM reading w JOIN recording r ON r.id=w.recording_id
            CROSS JOIN generate_series(1,410) n WHERE r.uid=%s
            RETURNING recording_id,freq_hz,width_hz,decoder_id
        ) INSERT INTO reading_minute
            (recording_id,freq_hz,width_hz,decoder_id,minute,state,passed,failed)
        SELECT channels.*,m,'empty',1,1 FROM channels CROSS JOIN generate_series(0,9) m""",
        (uid,),
    )
    page.goto(viewer.url + "#/recordings?tab=decoders")
    partial = page.get_by_text("not the whole archive", exact=False)
    expect(partial).to_be_visible()
    expect(health).to_contain_text("50.00%")
    follow(page.get_by_role("link", name="Next measurement page"))
    expect(health).to_contain_text("31.25%")
    expect(partial).to_be_visible()
    expect(page.get_by_role("link", name="Next measurement page")).to_have_count(0)
    follow(page.get_by_role("link", name="First measurement page"))
    expect(health).to_contain_text("50.00%")


def check(page: Page, viewer: Viewer) -> None:
    _prepare(viewer)
    page.goto(viewer.url + HOME)
    night = _card(page, "The night of Sat 25 Oct 2025")
    expect(night).to_contain_text("7 recordings")
    problem = night.get_by_role("listitem").filter(has_text="Sun 26 Oct 2025, 00:00:00 BST")
    expect(problem).to_contain_text("Decoder failed")
    late = night.get_by_role("listitem").filter(has_text="Sat 25 Oct 2025, 23:30:00 BST")
    expect(late).to_contain_text("Waiting for import")
    planned = night.get_by_role("listitem").filter(has_text="22:00:00 to 23:00:00")
    expect(planned).to_contain_text("Planned, not loaded yet")
    expect(night).to_contain_text("The schedule is unknown for some of the time")
    expect(page.locator("body")).not_to_contain_text("missed")
    expect(night).to_contain_text("The audio files of 1 recording could not be checked")
    for kind, name in (("call", "Calls"), ("message", "Messages"), ("signal", "Unknown signals")):
        tile = page.get_by_role("link", name=name).filter(has_text="this night")
        expect(tile.locator("b")).to_have_text(_number(viewer, kind))
    frames = page.get_by_role("link", name="control frames")
    expect(frames).to_have_text(f"{_number(viewer, 'frame')} control frames")
    expect(_card(page, "Heard for the first time").get_by_role("listitem")).to_have_count(5)
    reach = _card(page, "System status").get_by_role("listitem")
    expect(reach).to_have_count(2)  # this viewer has no folder of files
    expect(reach.filter(has_text="Saved data")).to_contain_text("Available")
    expect(reach.filter(has_text="Live radio")).to_contain_text("Not set up")
    expect(reach.filter(has_text="Checked")).to_have_count(2)

    problem.get_by_role("link").click()
    expect(page.get_by_text("The decoder program stopped again and again.")).to_be_visible()
    sides = page.get_by_role("table", name="Planned and actual")
    expect(sides.get_by_role("row").nth(1)).to_contain_text("Schedule unknown")
    expect(sides.get_by_role("row")).to_have_count(5)
    items = page.get_by_role("link", name="See its items")
    expect(items).to_have_attribute("href", f"#/search?recording={_uid('trunk')}")
    expect(page.get_by_text("ex-node")).to_be_hidden()
    page.get_by_text("Technical detail").click()
    expect(page.get_by_text("ex-node")).to_be_visible()
    page.go_back()
    expect(late).to_be_visible()

    # The late import and the failed recording arrive. Then the empty hour is known to be one.
    viewer.pg.execute("""UPDATE harvest_job SET state='done',digest='example',loaded=now(),error=NULL,
        expires=NULL""")
    page.reload()
    expect(planned).to_contain_text("Not recorded")
    expect(problem).to_have_count(0)
    expect(late).to_have_count(0)

    page.goto(viewer.url + "#/recordings")
    table = page.get_by_role("table", name="Recordings", exact=True)
    expect(table.locator("tbody tr")).to_have_count(7)
    expect(table.locator("tbody tr").first).to_contain_text("Searched, nothing found")
    expect(page.locator("main")).not_to_contain_text("false")
    form = page.get_by_role("search", name="Recordings")
    form.get_by_label("At most, minutes").fill("30")
    form.get_by_label("Receiver").select_option("EX-Receiver-2")
    form.get_by_role("button", name="Search").click()
    expect(table.locator("tbody tr")).to_have_count(2)
    page.get_by_role("button", name="Remove the filter At most 30 min").click()
    expect(table.locator("tbody tr")).to_have_count(3)

    page.goto(viewer.url + "#/recordings?" + NIGHT)
    line = page.get_by_role("group", name="Timeline of recordings")
    expect(line.locator(".tl-rec")).to_have_count(7)
    expect(line.locator(".tl-gap.not_recorded")).to_have_count(1)
    expect(line.locator(".tl-gap.idle")).to_have_count(1)
    expect(line.locator(".tl-over")).not_to_have_count(0)
    expect(page.locator(".tl-key")).to_contain_text("Receiver idle")
    page.get_by_text("gaps and overlaps as a table").click()
    gaps = page.get_by_role("table", name="Gaps and overlaps")
    idle = gaps.get_by_role("row").filter(has_text="Receiver idle")
    expect(idle).to_contain_text("02:00:00 to 02:30:00")

    detail = table.locator("tbody tr").first.locator('a[href^="#/recordings?recording="]')
    expect(detail).to_have_attribute("href", f"#/recordings?recording={'0' * 31}1")
    detail.click()
    searched = page.get_by_role("table", name="Decoders").get_by_role("row").nth(1)
    expect(searched).to_contain_text("Example quiet")
    expect(searched).to_contain_text("0:00 to 10:00")
    page.get_by_text("Technical detail").click()
    expect(page.get_by_text("example-quiet", exact=False)).to_be_visible()

    _history(page, viewer)
    _edges(page, viewer)
    _no_schedule(page, viewer)
    _newest_night(page, viewer)
    dropped_samples(page, viewer)
    _telemetry(page, viewer, keyboard_only=False)


def keyboard(page: Page, viewer: Viewer) -> None:
    _prepare(viewer)
    page.goto(viewer.url + HOME)
    night = _card(page, "The night of Sat 25 Oct 2025")
    late = night.get_by_role("listitem").filter(has_text="Waiting for import").get_by_role("link")
    expect(late.first).to_be_visible()
    viewer.tab_to(page, late.first)
    page.keyboard.press("Enter")
    expect(page.get_by_role("heading", name="Planned and actual")).to_be_visible()

    page.goto(viewer.url + "#/recordings?tab=jobs")
    jobs = page.get_by_role("table", name="Processing jobs")
    expect(jobs.locator("tbody tr")).to_have_count(8)
    stalled = jobs.locator("tbody tr").filter(has_text="Stalled")
    expect(stalled).to_contain_text("3 h ago")
    expect(stalled).to_contain_text("Not imported, so its time is not known")
    expect(stalled.get_by_text("ex-node")).to_be_hidden()
    viewer.tab_to(page, stalled.locator("summary"))
    page.keyboard.press("Enter")
    expect(stalled.get_by_text("ex-node")).to_be_visible()
    viewer.tab_to(page, page.get_by_role("link", name="Failed: 1"))
    page.keyboard.press("Enter")
    expect(jobs.locator("tbody tr")).to_have_count(1)

    page.goto(viewer.url + "#/recordings")
    form = page.get_by_role("search", name="Recordings")
    longest = form.get_by_label("At most, minutes")
    expect(longest).to_be_visible()
    viewer.tab_to(page, longest)
    page.keyboard.type("10")
    page.keyboard.press("Enter")
    expect(
        page.get_by_role("table", name="Recordings", exact=True).locator("tbody tr")
    ).to_have_count(1)
    for query, label, name in (
        ("limit=2", "Recordings", "clock-change"),
        ("tab=jobs&state=done&limit=2", "Processing jobs", "overlap"),
    ):
        page.goto(viewer.url + "#/recordings?" + query)
        rows = page.get_by_role("table", name=label, exact=True).locator("tbody tr")
        expect(rows).to_have_count(2)
        viewer.tab_to(page, page.get_by_role("button", name="Show more"))
        page.keyboard.press("Enter")
        expect(rows).to_have_count(4)
        detail = rows.nth(2).locator('a[href^="#/recordings?recording="]')
        expect(detail).to_have_attribute("href", f"#/recordings?recording={_uid(name)}")
        expect(detail).to_be_focused()
        if label == "Processing jobs":
            labels = rows.locator("td:first-child").all_inner_texts()
            assert len(set(labels)) == 4, labels
    _telemetry(page, viewer, keyboard_only=True)


def _history(page: Page, viewer: Viewer) -> None:
    page.goto(viewer.url + "#/recordings?" + NIGHT + "&low=450000000&receiver=EX-Receiver-1")
    table = page.get_by_role("table", name="Recordings", exact=True)
    timeline = page.get_by_role("group", name="Timeline of recordings")
    for scope in (table, timeline):
        detail = scope.locator('a[href^="#/recordings?recording="]')
        expect(detail).to_have_attribute("href", f"#/recordings?recording={_uid('trunk')}")
    form = page.get_by_role("search", name="Recordings")
    expect(form.get_by_label("Receiver")).to_be_visible()
    expect(form.get_by_label("Stage")).to_have_count(0)
    expect(table.get_by_role("columnheader", name="Stage")).to_have_count(0)
    for field, value, problem in (
        ("max", "1", "The minimum length cannot exceed the maximum."),
        ("high", "200", "The first centre frequency cannot exceed the last."),
        ("to", "2025-10-24T08:00", "The start must be before the end."),
    ):
        if field == "max":
            form.get_by_label("At least, minutes").fill("2")
        last = form.locator(f"[name={field}]")
        last.fill(value)
        form.get_by_role("button", name="Search").click()
        alert = form.get_by_role("alert")
        expect(alert).to_have_text(problem)
        expect(alert).to_be_visible()
        expect(last).to_be_focused()
        expect(last).to_have_accessible_description(problem)
        last.clear()

    page.goto(viewer.url + "#/recordings?from=2025-10-20T12:00Z&to=2025-11-01T12:00Z")
    expect(timeline.get_by_role("link")).to_have_count(7)
    page.get_by_role("button", name="Earlier timeline").click()
    expect(page.get_by_role("button", name="Later timeline")).to_be_enabled()
    expect(timeline.get_by_role("link")).to_have_count(0)
    page.get_by_role("button", name="Later timeline").click()
    expect(timeline.get_by_role("link")).to_have_count(7)
