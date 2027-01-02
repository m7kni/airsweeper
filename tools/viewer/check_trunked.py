"""Open the trunked tabs and follow a talkgroup to the very last frame."""

from __future__ import annotations

import os
from contextlib import nullcontext
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlencode

from playwright.sync_api import Locator, Page, Response, expect

from tests.viewer.data import trunked
from tools.viewer.check_calls import keys, load
from tools.viewer.check_player import press, tone, until, watch
from tools.viewer.check_search import catch_up, prepare
from tools.viewer.run import Viewer

SOUND = True
INCIDENT = {"from": trunked.END.isoformat(), "to": (trunked.END + timedelta(hours=1)).isoformat()}
DATE = {"from": trunked.START.isoformat(), "to": trunked.END.isoformat()}


def address(**filters: str) -> str:
    return "#/trunked?" + urlencode(DATE | filters)


def tabs(page: Page, name: str) -> Locator:
    return page.get_by_role("navigation", name="Trunked radio views").get_by_role(
        "link", name=name, exact=True
    )


def shot(page: Page, viewer: Viewer, tab: str) -> None:
    # The runner's --shots captures the end. Keep the other tabs too when asked for a visual pass.
    if output := os.environ.get("TRUNKED_TAB_SHOTS"):
        page.screenshot(path=Path(output) / f"trunked-{viewer.theme}-{tab}.png")


def initialise(viewer: Viewer) -> None:
    with TemporaryDirectory() as scratch:
        trunked.fill(viewer.pg, Path(scratch))
    prepare(viewer)


def _tabs(page: Page, viewer: Viewer) -> None:
    expect(page.get_by_role("link", name="Channels 71")).to_be_visible()
    expect(page.get_by_role("link", name="Systems 4")).to_have_count(0)
    shot(page, viewer, "overview")
    tabs(page, "Channels").click()
    channels = page.get_by_role("table", name="Trunked channels").locator("tbody tr")
    expect(page.get_by_text("Top 40 of 71", exact=True)).to_be_visible()
    expect(channels).to_have_count(40)
    shot(page, viewer, "channels")
    page.get_by_role("link", name="Show all", exact=True).click()
    expect(channels).to_have_count(71)

    tabs(page, "Talkgroups").click()
    timeline = page.get_by_role("link", name="Timeline for EX-Group")
    expect(timeline).to_be_visible()
    shot(page, viewer, "talkgroups")
    # Another recording names the same group nine days before this period.
    page.get_by_role("link", name="EX-Group", exact=True).click()
    expect(page.locator("#total")).to_have_text("135 items")
    expect(page.locator("#view .count")).to_have_text("135 items")
    page.go_back()
    activity = page.get_by_role("table", name="Activity timeline")
    page.get_by_role("link", name="2 calls for EX-Group").click()
    expect(activity.locator("tbody tr")).to_have_count(2)
    expect(activity.get_by_role("row").filter(has_text="Call")).to_have_count(2)
    page.go_back()
    timeline.click()
    for title in ("Call", "Encrypted", "Grant", "Registration"):
        expect(activity.get_by_text(title, exact=False).first).to_be_visible()
    shot(page, viewer, "talkgroup-timeline")
    page.go_back()

    tabs(page, "Who talks to whom").click()
    pairs = page.get_by_role("table", name="Directed pairs")
    expect(pairs.get_by_role("row").nth(1)).to_contain_text("EX-Handset")
    voice = page.get_by_role("checkbox", name="Voice calls only")
    voice.check()
    expect(pairs.locator("tbody tr")).to_have_count(1)
    expect(pairs.locator("tbody")).to_contain_text("Call")
    voice.uncheck()
    shot(page, viewer, "pairs")
    pairs.get_by_role("link", name="1 item from EX-Peer to EX-Handset").click()
    expect(page.locator("#trunk-total")).to_have_text("1 item")
    expect(activity.get_by_text("Text", exact=True)).to_be_visible()
    page.go_back()

    tabs(page, "Handsets").click()
    page.get_by_role("link", name="Timeline for EX-Handset").click()
    counts = page.get_by_role("group", name="Activity counts")
    for title in ("Registration (44)", "Status (1)", "Text (3)", "Location (1)", "Call (2)"):
        expect(counts.get_by_text(title, exact=True)).to_be_visible()
    shot(page, viewer, "handsets")


def _paging(page: Page, viewer: Viewer) -> None:
    page.goto(viewer.url + address(tab="groups"))
    frames = page.get_by_role("link", name="Frames for EX-Group")
    expect(frames).to_be_visible()
    wanted = [key for (key,) in viewer.pg.execute("""SELECT e.event_key FROM event e
        JOIN recording r ON r.id=e.recording_id
        WHERE e.kind='frame' AND e.t>=%s AND e.t<%s AND e.fields#>>'{decoded,talkgroup}'='EX-Group'
        ORDER BY e.t DESC,e.uid DESC,r.uid DESC""", (trunked.START, trunked.END))]  # fmt: skip
    with TemporaryDirectory() as scratch:
        late = trunked.recording("ex-browser-late")
        late.heard("dmr", 7, decoded={"type": "late control", **trunked.GROUP_FIELDS})
        for second, mode in enumerate(("dmr", "nxdn"), 10):
            late.heard(mode, second, decoded={"type": "control"}, parties=[
                {"scheme": f"{mode}-radio", "value": "710", "role": "source"},
            ])  # fmt: skip
        trunked.install(viewer.pg, Path(scratch), late)
    frames.click()
    total = page.locator("#trunk-total")
    expect(total).to_have_text("133 frames")
    counts = page.get_by_role("group", name="Frame type counts")
    expect(counts.get_by_role("link", name="channel grant (45)")).to_be_visible()
    expect(counts.get_by_role("link", name="other control", exact=False)).to_have_count(0)
    shot(page, viewer, "frames")

    frame_rows = page.get_by_role("table", name="Frames", exact=True).locator("tbody tr")
    more = page.get_by_role("button", name="Show more")
    for n in (80, 120, 133):
        more.click()
        expect(frame_rows).to_have_count(n)
    expect(more).to_be_hidden()
    assert frame_rows.evaluate_all("rows => rows.map(row => row.dataset.key)") == wanted
    expect(page.get_by_text("1 new frame arrived.", exact=False)).to_be_visible()
    expect(total).to_have_text("133 frames")
    one = frame_rows.last.get_by_role("link", name="Workbench")
    found = viewer.pg.execute(
        "SELECT r.uid FROM event e JOIN recording r ON r.id=e.recording_id WHERE e.event_key=%s",
        (wanted[-1],),
    ).fetchone()
    assert found is not None
    [recording] = found
    expect(one).to_have_attribute("href", f"#/workbench?recording={recording.hex}&key={wanted[-1]}")
    one.click()
    expect(page.get_by_role("heading", name="Signal workbench", level=1)).to_be_visible()
    page.go_back()
    expect(frame_rows).to_have_count(133)
    page.get_by_role("button", name="Refresh list").click()
    expect(total).to_have_text("At least 133 frames")
    catch_up(viewer)
    page.get_by_role("button", name="Refresh counts").click()
    expect(total).to_have_text("134 frames")

    page.goto(viewer.url + address(tab="frames"))
    radio = page.get_by_label("Radio identity")
    radio.fill("710")
    page.get_by_role("button", name="Apply filters").click()
    expect(page.get_by_role("button", name="NXDN 710")).to_be_visible()
    page.get_by_role("button", name="DMR 710").click()
    expect(total).to_have_text("1 frame")
    expect(radio).to_have_value("710")
    expect(page.get_by_role("button", name="Remove the filter Radio: DMR 710")).to_be_visible()
    page.get_by_label("System", exact=True).select_option("NXDN")
    page.get_by_role("button", name="Apply filters").click()
    expect(page.get_by_role("button", name="Remove the filter Radio: NXDN 710")).to_be_visible()
    expect(page.get_by_role("table", name="Frames", exact=True)).to_contain_text("NXDN")


def _signalling_count(page: Page, response: Response) -> None:
    """A bounded identity scan may need several requests, even for this one minute."""
    total = page.locator("#trunk-total")
    further = page.get_by_role("button", name="Count further")
    marker = None
    counted = 0
    before = None
    # This fixture has at most one distinct timestamp per second, including ties.
    for _ in range(61):
        assert response.ok, response.text()
        data = response.json()
        if marker is None:
            marker = data["marker"]
        assert marker and data["marker"] == marker
        counted += data["events"]
        if not data["after"]:
            assert data["count_state"] == "exact" and counted == 66
            expect(total).to_have_text("66 frames")
            expect(further).to_have_count(0)
            return
        edge = datetime.fromisoformat(data["searched_back_to"])
        assert before is None or edge < before
        before = edge
        expect(total).to_contain_text(f"At least {counted} frame")
        with page.expect_response("**/api/v1/trunked/summary?*") as reply:
            further.press("Enter")
        response = reply.value
    raise AssertionError("Signalling count never reached the start of the minute")


def _filters(page: Page, viewer: Viewer) -> None:
    page.clock.set_fixed_time(trunked.START + timedelta(days=1))
    page.goto(viewer.url + address(tab="frames", group=trunked.GROUP))
    page.get_by_role("button", name="Last 7 days").click()
    total = page.locator("#trunk-total")
    expect(total).to_have_text("134 frames")
    page.get_by_role("button", name="All dates").click()
    expect(total).to_have_text("135 frames")
    page.get_by_role("button", name="Choose a time range").click()
    dialog = page.get_by_role("dialog", name="Choose a time range")
    dialog.get_by_label("From").fill("2025-01-05T00:01")
    dialog.get_by_label("Before").fill("2025-01-05T00:02")
    dialog.get_by_role("button", name="Search").click()
    expect(total).to_have_text("133 frames")
    page.get_by_label("Radio identity").fill(trunked.RADIO)
    page.get_by_label("Slot", exact=True).fill("2")
    page.get_by_role("button", name="Apply filters").click()
    expect(total).to_have_text("66 frames")
    page.get_by_text("Signalling filters", exact=True).click()
    page.get_by_label("System", exact=True).select_option("DMR")
    for label, value in (
        ("Network", "72"),
        ("Site", "6"),
        ("Opcode", "3"),
        ("Service", "test service"),
        ("Colour code", "4"),
    ):
        page.get_by_label(label, exact=True).fill(value)
    page.get_by_label("Protection", exact=True).select_option("clear")
    with page.expect_response("**/api/v1/trunked/summary?*") as reply:
        page.get_by_role("button", name="Apply filters").click()
    expect(page.get_by_role("button", name="Remove the filter Network: 72")).to_be_visible()
    _signalling_count(page, reply.value)
    page.get_by_label("Site", exact=True).fill("99")
    page.get_by_role("button", name="Apply filters").click()
    expect(page.get_by_text("No frames matched", exact=True)).to_be_visible()
    expect(total).to_have_text("0 frames")
    page.go_back()
    expect(total).to_have_text("66 frames")
    expect(page.get_by_label("Site", exact=True)).to_have_value("6")


def _busy_rows(viewer: Viewer, rows: int, *, first: int = 1) -> None:
    viewer.pg.execute(
        """INSERT INTO event(t,freq_hz,uid,event_key_bytes,recording_id,protocol_id,
        decoder_id,kind,checked,frame_type)
        SELECT t+n*interval '1 millisecond',freq_hz,left(k,32)::uuid,decode(k,'hex'),recording_id,
            protocol_id,decoder_id,kind,checked,'busy'
        FROM (SELECT * FROM event WHERE frame_type='channel grant' LIMIT 1) original,
            (SELECT n,encode(sha256(int8send(n)),'hex') k FROM generate_series(%s::int,%s) n) numbers""",
        (first, rows),
    )
    viewer.pg.execute("UPDATE batch SET copied=clock_timestamp()")


def _busy(page: Page, viewer: Viewer) -> None:
    _busy_rows(viewer, 10001)
    catch_up(viewer)
    page.goto(viewer.url + address(tab="channels", frame="busy"))
    channels = page.get_by_role("table", name="Trunked channels")
    expect(channels).to_contain_text("10,001")
    tabs(page, "Frames").click()
    total = page.locator("#trunk-total")
    expect(total).to_have_text("10,001 frames")
    # A signalling filter still needs the bounded walk over decoder fields.
    page.goto(viewer.url + address(tab="channels", frame="busy", protection="clear"))
    expect(channels).to_contain_text("10,000")
    shot(page, viewer, "busy-channels")
    page.get_by_role("button", name="Older activity").click()
    expect(channels.get_by_role("row").nth(1).get_by_role("cell").nth(4)).to_have_text("1")
    tabs(page, "Frames").click()
    expect(total).to_have_text("1 frame")
    page.get_by_role("button", name="Search the whole period").click()
    expect(total).to_contain_text("At least 10,000 frames")
    shot(page, viewer, "busy-frames")
    page.get_by_role("button", name="Count further").press("Enter")
    expect(total).to_have_text("10,001 frames")
    expect(total).to_be_focused()


def _incident(viewer: Viewer) -> list[str]:
    assert viewer.audio
    made = trunked.recording("ex-incident", trunked.END)
    made.heard("dmr", 9, decoded={
        "type": "channel grant", "channel": 12, "grant_slot": 1, "slot": 2,
        "source": "EX-One", "talkgroup": "EX-Amber", "group": True,
    })  # fmt: skip
    files = []
    for n, (group, at, channel, slot, source) in enumerate(
        (
            ("Amber", 10, 2, 1, "One"),
            ("Blue", 11, 2, 2, "Two"),
            ("Green", 12, 4, 1, "Three"),
            ("Amber", 18, 2, 1, "One"),
        )
    ):
        name = f"ex-incident-{n}.mp3"
        files.append(name)
        made.add("calls", "dmr", at, channel, slot=slot, seconds=4, status="audio", file=name,
                 talkgroup=f"EX-{group}", source=f"EX-{source}", group=True)  # fmt: skip
        tone(viewer.audio / name, 0.7, pitch=400 + 50 * n)
    load(viewer, made)
    by_name = keys(viewer)
    viewer.pg.execute(
        """INSERT INTO transcript(event_key,model,version,state,text,attempts,priority,settings,
           run_started,source,digest) VALUES (%s,'example','1','done','Invented lantern',1,1,
           '{}',now(),'example','example')""",
        (by_name[files[0]],),
    )
    catch_up(viewer)
    return [by_name[name] for name in files]


def _listen(page: Page, viewer: Viewer, calls: list[str]) -> None:
    first, _, _, last = calls
    page.goto(viewer.url + address(tab="timeline", **INCIDENT))
    activity = page.get_by_role("table", name="Activity timeline")
    expect(activity.locator("tbody tr")).to_have_count(5)
    plot = page.get_by_role("region", name="Timeline chart")
    positions = []
    for lane, group in (
        ("450.025 MHz · Slot 1", "Amber"),
        ("450.025 MHz · Slot 2", "Blue"),
        ("450.050 MHz · Slot 1", "Green"),
    ):
        row = plot.get_by_role("group", name=lane, exact=True)
        box = row.get_by_role("link", name=f"Call: EX-{group}").first.bounding_box()
        assert box
        positions.append(box)
    amber, blue, green = positions
    assert amber["y"] < blue["y"] < green["y"]
    for n, box in enumerate(positions):
        assert abs(box["width"] - amber["width"]) < 1
        assert abs(box["x"] - amber["x"] - n * amber["width"] / 4) < 1
    shot(page, viewer, "incident")
    plot.get_by_role("link", name="Grant: EX-Amber").click()
    expect(page.locator("#panel").get_by_role("heading", name="This call")).to_be_visible()
    assert f"item={first}" in page.url
    page.go_back()
    page.get_by_label("Talkgroup", exact=True).fill("EX-Amber")
    page.get_by_role("button", name="Apply filters").click()
    expect(activity.locator("tbody tr")).to_have_count(3)
    row = activity.get_by_role("row").filter(has_text="Invented lantern")
    expect(row).to_contain_text("4.0 s")
    watch(page)
    row.get_by_role("button", name="Play", exact=True).click()
    until(page, "key => window.starts[0]?.[0] === key", arg=first)
    press(page, "Clear the queue and close the player")
    shot(page, viewer, "activity")
    page.get_by_role("link", name="Grant (1)").click()
    expect(activity.locator("tbody tr")).to_have_count(1)
    expect(activity).to_contain_text("Channel 12 Slot 1")
    activity.get_by_role("link", name="Possible voice call").click()
    expect(page.get_by_role("complementary", name="Details")).to_be_visible()
    assert f"item={first}" in page.url
    page.go_back()
    page.go_back()
    tabs(page, "Affiliations").click()
    expect(page.get_by_role("table", name="Observed affiliations")).to_contain_text("EX-One")
    shot(page, viewer, "affiliations")
    tabs(page, "Talkgroups").click()
    page.evaluate("window.starts = []")
    page.get_by_role("button", name="Play talkgroup EX-Amber").click()
    until(page, "() => window.starts.length >= 2")
    assert page.evaluate("window.starts.map(([key]) => key)") == [first, last]
    press(page, "Clear the queue and close the player")
    page.get_by_role("link", name="Open in Calls: EX-Amber").click()
    expect(page.locator("#c-talkgroup")).to_have_value("EX-Amber")
    results = page.get_by_role("region", name="Results").get_by_role("listitem")
    expect(results).to_have_count(2)
    assert results.evaluate_all("rows => rows.map(row => row.dataset.key)") == [last, first]


def _scanner(page: Page, viewer: Viewer, calls: list[str]) -> None:
    page.goto(viewer.url + address(tab="scanner", **INCIDENT))
    wall = page.get_by_role("region", name="Scanner wall")
    start = wall.get_by_role("button", name="Play incident")
    expect(start).to_be_enabled()
    # This is a hash navigation. The player and its listener from _listen persist.

    def listen(*order: int) -> None:
        page.evaluate("window.starts = []")
        start.click()
        until(page, "n => window.starts.length >= n", arg=len(order))
        expect(
            page.get_by_role("button", name=f"Queue: {len(order)} of {len(order)}", exact=True)
        ).to_be_visible()
        observed = page.evaluate("window.starts.map(([key]) => key)")
        assert [calls.index(key) for key in observed] == list(order)
        press(page, "Clear the queue and close the player")

    listen(0, 1, 2, 3)
    hold = wall.get_by_role("button", name="Hold DMR EX-Amber")
    hold.click()
    listen(0, 3)
    hold.click()
    wall.get_by_role("button", name="Avoid DMR EX-Green").click()
    wall.get_by_role("button", name="Priority DMR EX-Blue").click()
    shot(page, viewer, "scanner")
    listen(1, 0, 3)
    wall.get_by_role("button", name="Avoid DMR EX-Amber").click()
    wall.get_by_role("button", name="Avoid DMR EX-Blue").click()
    expect(start).to_be_disabled()


def _rank_controls(page: Page, viewer: Viewer) -> None:
    page.goto(viewer.url + address(tab="channels", freq="450012500"))
    channel = page.get_by_label("Channel (MHz)", exact=True)
    rows = page.get_by_role("table", name="Trunked channels").locator("tbody tr")
    expect(channel).to_have_value("450.0125")
    expect(rows).to_have_count(1)
    for entered, shown in (("450.025", "450.025 MHz"), ("450037500 Hz", "450.0375 MHz")):
        channel.fill(entered)
        page.get_by_role("button", name="Apply filters").click()
        expect(rows).to_have_count(1)
        expect(rows.first).to_contain_text(shown)
    channel.fill("")
    page.get_by_role("button", name="Apply filters").click()
    order = page.get_by_label("Sort by", exact=True)
    order.select_option("-freq")
    expect(rows).to_have_count(40)
    expect(rows.first).to_contain_text("450.875 MHz")
    page.get_by_role("link", name="Show all", exact=True).click()
    expect(rows).to_have_count(71)
    expect(rows.first).to_contain_text("450.875 MHz")
    tabs(page, "Talkgroups").click()
    group = page.get_by_role("listitem").filter(
        has=page.get_by_role("heading", name="EX-Group", exact=True)
    )
    expect(group).to_contain_text("DMR")
    expect(group).to_contain_text("450.000 MHz")


def _scanner_beyond_first_page(page: Page, viewer: Viewer) -> None:
    start = trunked.END + timedelta(hours=2)
    made = trunked.recording("ex-wall-ranks", start)
    for n in range(41):
        made.add("calls", "dmr", n + 10, seconds=1, status="ok",
                 talkgroup="EX-Recent", source="EX-Unit", group=True)  # fmt: skip
    for n, group in enumerate(("EX-Old", "EX-Earlier")):
        made.add("calls", "dmr", n + 1, seconds=1, status="audio", file=f"ex-incident-{n}.mp3",
                 talkgroup=group, source="EX-Unit", group=True)  # fmt: skip
    load(viewer, made)
    catch_up(viewer)
    page.goto(
        viewer.url
        + address(
            tab="scanner",
            **{"from": start.isoformat(), "to": (start + timedelta(minutes=2)).isoformat()},
        )
    )
    activity = page.get_by_role("table", name="Activity timeline").locator("tbody")
    expect(activity.locator("tr")).to_have_count(40)
    expect(activity).not_to_contain_text("EX-Old")
    expect(activity).not_to_contain_text("EX-Earlier")
    wall = page.get_by_role("region", name="Scanner wall")
    expect(wall.get_by_role("button", name="Hold DMR EX-Old")).to_be_visible()
    expect(wall.get_by_role("button", name="Hold DMR EX-Earlier")).to_be_visible()
    expect(wall.get_by_role("status")).to_contain_text("2 of 2 stored group calls selected")
    page.get_by_role("button", name="Show more").click()
    expect(activity.locator("tr")).to_have_count(43)
    expect(wall.get_by_role("status")).to_contain_text("2 of 2 stored group calls selected")


def check(page: Page, viewer: Viewer) -> None:
    initialise(viewer)
    page.goto(viewer.url + address())
    _tabs(page, viewer)
    _rank_controls(page, viewer)
    calls = _incident(viewer)
    _listen(page, viewer, calls)
    _scanner(page, viewer, calls)
    _scanner_beyond_first_page(page, viewer)
    _paging(page, viewer)
    _filters(page, viewer)
    _busy(page, viewer)


def _busy_keyboard(page: Page, viewer: Viewer) -> None:
    _busy_rows(viewer, 20001)
    page.goto(viewer.url + address(tab="frames", frame="busy", protection="clear"))
    total = page.locator("#trunk-total")
    further = page.get_by_role("button", name="Count further")
    expect(further).to_be_visible()
    viewer.tab_to(page, further)
    fault = "503 for /api/v1/trunked/summary"
    viewer.expected.add(fault)
    with viewer.pg.transaction():
        viewer.pg.execute("LOCK TABLE protocol IN ACCESS EXCLUSIVE MODE")
        page.keyboard.press("Enter")
        expect(page.get_by_role("button", name="Count again")).to_be_focused()
    viewer.expected.remove(fault)
    page.keyboard.press("Enter")
    expect(total).to_contain_text("At least ", timeout=30_000)
    expect(further).to_be_focused(timeout=30_000)
    shot(page, viewer, "count-focus")
    # The walk can fill a partial page within its time budget, so keep counting until exact.
    for _ in range(20):
        if total.inner_text() == "20,001 frames":
            break
        page.keyboard.press("Enter")
        expect(total).to_contain_text("frames", timeout=30_000)
    expect(total).to_have_text("20,001 frames", timeout=30_000)
    expect(total).to_be_focused(timeout=30_000)
    more = page.get_by_role("button", name="Show more")
    viewer.tab_to(page, more, most=150)
    fault = "503 for /api/v1/trunked/items"
    viewer.expected.add(fault)
    with viewer.pg.transaction():
        viewer.pg.execute("LOCK TABLE protocol IN ACCESS EXCLUSIVE MODE")
        page.keyboard.press("Enter")
        expect(page.get_by_role("button", name="Continue Frames")).to_be_focused()
    viewer.expected.remove(fault)
    shot(page, viewer, "continue")
    rows = page.get_by_role("table", name="Frames", exact=True).locator("tbody tr")
    for n in (40, 80):
        page.keyboard.press("Enter")
        expect(rows.nth(n).locator("button[data-open]")).to_be_focused()
        until(page, "document.activeElement.matches(':focus-visible')")
        expect(rows).to_have_count(n + 40)
        if n == 40:
            viewer.tab_to(page, more, most=150)
    shot(page, viewer, "row-focus")
    wanted = viewer.pg.execute(
        "SELECT event_key FROM event WHERE frame_type='busy' ORDER BY t DESC LIMIT 120"
    )
    assert rows.evaluate_all("rows => rows.map(row => row.dataset.key)") == [k for (k,) in wanted]


def _count_further(page: Page, viewer: Viewer, summary: str, *, interrupt: bool) -> Response:
    """Retry one busy continuation, never a failed retry or a different request."""
    fault = "503 for /api/v1/trunked/summary"
    viewer.expected.add(fault)
    try:
        with viewer.pg.transaction() if interrupt else nullcontext():
            if interrupt:
                viewer.pg.execute("LOCK TABLE protocol IN ACCESS EXCLUSIVE MODE")
            with page.expect_response(summary) as reply:
                page.keyboard.press("Enter")
            response = reply.value
    finally:
        viewer.expected.remove(fault)
    if interrupt:
        assert response.status == 503, response.text()
    if response.status != 503:
        return response
    error = response.json()["error"]
    assert error["code"] == "too_busy" and error["retry"] is True, error
    expect(page.get_by_role("button", name="Count again")).to_be_focused()
    with page.expect_response(summary) as retry:
        page.keyboard.press("Enter")
    assert retry.value.url == response.url
    return retry.value


def _burst(page: Page, viewer: Viewer) -> None:
    """Continue through the same recording at one frame per millisecond."""
    _busy_rows(viewer, 500001, first=20002)
    viewer.pg.execute("ANALYSE event")
    further = page.get_by_role("button", name="Count further")
    total = page.locator("#trunk-total")
    summary = "**/api/v1/trunked/summary?*"
    marker = None
    counted = 0
    before = trunked.END
    # Exercise a real busy response mid-count in one run. Leave the other uninterrupted.
    interrupt = viewer.theme == "light"
    while True:
        if marker is None:
            with page.expect_response(summary) as reply:
                page.reload()
            response = reply.value
        else:
            response = _count_further(page, viewer, summary, interrupt=interrupt)
            interrupt = False
        assert response.ok, response.text()
        data = response.json()
        if marker is None:
            marker = data["marker"]
            expect(further).to_be_visible()
            viewer.tab_to(page, further)
        assert marker and data["marker"] == marker
        # Every timestamp in this burst is unique. Check each section independently.
        start = datetime.fromisoformat(data["searched_back_to"]) if data["after"] else trunked.START
        assert start < before
        assert viewer.pg.execute(
            "SELECT count(*) FROM event WHERE frame_type='busy' AND t>=%s AND t<%s",
            (start, before),
        ).fetchone() == (data["events"],)
        before = start
        counted += data["events"]
        if not data["after"]:
            break
        expect(total).to_contain_text(f"At least {counted:,} frames")
        expect(further).to_be_focused()
    assert counted == 500001 and data["count_state"] == "exact"
    expect(total).to_have_text("500,001 frames")
    expect(total).to_be_focused()


def keyboard(page: Page, viewer: Viewer) -> None:
    initialise(viewer)
    page.goto(viewer.url + address())
    viewer.tab_to(page, tabs(page, "Talkgroups"))
    page.keyboard.press("Enter")
    frames = page.get_by_role("link", name="Frames for EX-Group")
    expect(frames).to_be_visible()
    viewer.tab_to(page, frames)
    page.keyboard.press("Enter")
    grant = page.get_by_role("link", name="channel grant (45)")
    expect(grant).to_be_visible()
    viewer.tab_to(page, grant)
    page.keyboard.press("Enter")
    expect(page.locator("#trunk-total")).to_have_text("45 frames")
    first = page.get_by_role("table", name="Frames", exact=True).locator("tbody button").first
    viewer.tab_to(page, first)
    page.keyboard.press("Enter")
    panel = page.get_by_role("complementary", name="Details")
    expect(panel).to_be_visible()
    expect(panel.get_by_role("heading", name="EX-Handset to EX-Group", exact=True)).to_be_visible()
    calls = _incident(viewer)
    page.goto(viewer.url + address(tab="timeline", **INCIDENT))
    viewer.tab_to(page, page.get_by_text("Timeline as a table", exact=True))
    page.keyboard.press("Enter")
    events = page.get_by_role("table", name="Timeline events")
    expect(events.get_by_role("row").filter(has_text="EX-Blue")).to_contain_text("Slot 2")
    shot(page, viewer, "incident-table")
    viewer.tab_to(page, events.get_by_role("link", name="Open call: Call: EX-Blue"))
    page.keyboard.press("Enter")
    expect(page.locator("#panel").get_by_role("heading", name="This call")).to_be_visible()
    assert f"item={calls[1]}" in page.url
    _busy_keyboard(page, viewer)
    _burst(page, viewer)
