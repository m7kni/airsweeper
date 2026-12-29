"""Open an invented message, then explore a dense recording and its stored and raw pictures."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

from playwright.sync_api import Locator, Page, expect

from tests.viewer.data import RATE as EVENING_RATE
from tests.viewer.data.workbench import CENTRE, DENSE, DURATION, IDENTITY, RATE, with_spectrum
from tools.viewer.check_player import until
from tools.viewer.check_search import prepare
from tools.viewer.run import Viewer, _run


def _params(page: Page) -> dict[str, list[str]]:
    return parse_qs(urlsplit(page.url).fragment.partition("?")[2])


def _message(page: Page, viewer: Viewer) -> tuple[str, str]:
    prepare(viewer)  # the shared detail panel also reads the identity summaries
    [(key, uid)] = viewer.pg.execute(
        """SELECT e.event_key,r.uid FROM event e JOIN recording r ON r.id=e.recording_id
        JOIN document d ON d.event_id=e.id WHERE d.text LIKE 'Test 1000:%%'""",
    ).fetchall()
    page.goto(f"{viewer.url}#/home?item={key}&rec={uid.hex}")
    signal = page.locator("#panel").get_by_role("link", name="See the signal")
    expect(signal).to_be_visible()
    return key, uid.hex


def _opened(page: Page, key: str, recording: str) -> None:
    expect(page.get_by_role("heading", name="Signal workbench")).to_be_visible()
    assert _params(page) == {"key": [key], "recording": [recording]}
    expect(page.get_by_role("table", name="Visible items")).to_contain_text("900 s")


def keyboard(page: Page, viewer: Viewer) -> None:
    key, recording = _message(page, viewer)
    viewer.tab_to(page, page.locator("#panel").get_by_role("link", name="See the signal"))
    page.keyboard.press("Enter")
    _opened(page, key, recording)
    plot = page.get_by_role("group", name="Waterfall", exact=True)
    average = page.get_by_label("Averaging")
    expect(average).to_be_disabled()
    expect(page.get_by_text("No clip storage is set up.", exact=False)).to_have_count(1)
    viewer.tab_to(page, plot)
    page.keyboard.press("+")
    page.keyboard.press("ArrowDown")
    expect(page.get_by_role("table", name="Visible items")).to_contain_text("900 s")
    page.keyboard.press("Enter")
    expect(page.get_by_role("button", name=re.compile(r"message at 900 s"))).to_be_focused()
    page.keyboard.press("Enter")
    expect(page.locator("#panel").get_by_role("link", name="See the signal")).to_be_visible()
    assert _params(page)["item"] == [key]
    assert _params(page)["rec"] == [recording]
    page.keyboard.press("Escape")
    expect(page.locator("#panel")).not_to_be_visible()
    _sparse_window(page, viewer, key, recording)
    page.evaluate("window.scrollTo(0, 0)")


def _sparse_window(page: Page, viewer: Viewer, key: str, recording: str) -> None:
    """Earlier decoder windows do not turn a sparse view into a density plot."""
    viewer.pg.execute(
        """WITH added AS (INSERT INTO event(t,sample_start,freq_hz,uid,event_key_bytes,recording_id,decoder_id,
            protocol_id,kind,checked,seconds,fields)
        SELECT e.t - (10+i*0.001)*interval '1 second',e.sample_start-24000000-i*2400,
            e.freq_hz,g.key::uuid,decode(g.key||g.key,'hex'),e.recording_id,e.decoder_id,e.protocol_id,
            CASE WHEN i=0 THEN 'call'::event_kind ELSE 'frame'::event_kind END,'passed',30,
            CASE i%%3 WHEN 0 THEN '{"timing":"window"}'::jsonb
                WHEN 1 THEN '{"decoded":{"metadata_only":true}}'::jsonb
                ELSE '{"facts":{"time_basis":"range","time_window_s":30}}'::jsonb END
        FROM event e CROSS JOIN (SELECT i,md5('invented earlier window '||i) AS key
            FROM generate_series(0,270) s(i)) g WHERE e.event_key=%s
        RETURNING recording_id,decoder_id)
        -- Publish the changed batch with the events, as the loader does.
        UPDATE batch b SET rows=b.rows+a.n,copied=clock_timestamp()
        FROM (SELECT recording_id,decoder_id,count(*) n FROM added GROUP BY 1,2) a
        WHERE b.recording_id=a.recording_id AND b.decoder_id=a.decoder_id""",
        (key,),
    )
    page.goto("about:blank")
    with page.expect_response(
        lambda reply: urlsplit(reply.url).path.endswith(f"/{recording}/overlay")
    ) as seen:
        page.goto(f"{viewer.url}#/workbench?recording={recording}&key={key}")
    overlay = seen.value.json()
    assert overlay["mode"] == "items", "earlier search windows displaced selectable items"
    assert [(one["second"], one["seconds"]) for one in overlay["items"]] == [(890, 30), (900, None)]
    chosen = page.get_by_role("button", name=re.compile(r"message at 900 s"))
    viewer.tab_to(page, chosen)
    page.keyboard.press("Enter")
    expect(page.locator("#panel").get_by_role("link", name="See the signal")).to_be_visible()
    assert _params(page)["item"] == [key]
    page.keyboard.press("Escape")


def _linked_interval(
    page: Page, viewer: Viewer, recording: str, key: str, first: int, samples: int, rate: int
) -> None:
    page.goto("about:blank")
    with page.expect_response(
        lambda reply: urlsplit(reply.url).path.endswith(f"/{recording}/overlay")
    ) as seen:
        page.goto(
            f"{viewer.url}#/workbench?recording={recording}&key={key}&first={first}&samples={samples}"
        )
    assert _params(page) == {
        "recording": [recording],
        "key": [key],
        "first": [str(first)],
        "samples": [str(samples)],
    }
    asked = parse_qs(urlsplit(seen.value.url).query)
    actual = [round(float(asked[name][0]) * rate) for name in ("first", "stop")]
    assert actual == [first, first + samples], "workbench ignored the linked sample interval"


def _tile(url: str) -> bool:
    return bool(re.search(r"/spectrum/\d+/\w+/\d+/\d+$", urlsplit(url).path))


def _pixels(page: Page, x: int = 160, y: int = 110) -> list[int]:
    # The same pixel check runs in Workbench and Measure, not in the player.
    return page.locator("main canvas").evaluate(
        "(c, [x, y]) => [...c.getContext('2d').getImageData(x, y, 1, 8).data]", [x, y]
    )


def _shot(page: Page, viewer: Viewer, state: str) -> None:
    if path := os.environ.get("WORKBENCH_SHOTS"):
        page.evaluate("window.scrollTo(0, 0)")
        page.screenshot(path=Path(path) / f"workbench-{viewer.theme}-{state}.png", full_page=True)


def _scroll(page: Page, viewer: Viewer, recording: str) -> None:
    """An old tile read really waits on the database, then the moving viewport drops it."""
    plot = page.get_by_role("group", name="Waterfall", exact=True)
    plot.hover()
    before = _pixels(page, 330, 165)[:4]
    with viewer.pg.transaction():
        viewer.pg.execute("SET LOCAL lock_timeout='3s'")
        viewer.pg.execute("LOCK viewer_derived.spectrum IN ACCESS EXCLUSIVE MODE")
        with page.expect_request(lambda request: _tile(request.url)) as waiting:
            page.get_by_role("button", name="Zoom in", exact=True).click()
        assert _pixels(page)[:4] == before, (
            "zoom lost the previous stored spectrum at its new position"
        )
        pending = waiting.value.url
        before_drag = _pixels(page)
        plot.hover()
        box = plot.bounding_box()
        assert box
        page.mouse.down()
        with page.expect_event(
            "requestfailed", lambda request: request.url == pending
        ) as cancelled:
            page.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 5, steps=3)
        panned = _pixels(page)
        assert panned[3] == 255, "drag blanked the overlapping stored spectrum"
        assert panned != before_drag, "drag left the previous spectrum in place"
        page.mouse.up()
        assert cancelled.value.failure == "net::ERR_ABORTED"
    expect(page.get_by_role("status", name="").filter(has_text="Stored spectrum")).to_be_visible()
    counts: list[list[float]] = []
    loaded = 0
    for step in (480, -320, -400):
        tiles = []

        def observed(reply, tiles=tiles):
            if _tile(reply.url) and reply.ok:
                tiles.append(json.loads(reply.headers["signal"]))

        page.on("response", observed)
        try:
            plot.hover()
            with page.expect_response(
                lambda reply: reply.url.split("?")[0].endswith(f"/{recording}/overlay")
            ) as seen:
                page.mouse.wheel(0, step)
            request = parse_qs(urlsplit(seen.value.url).query)
            window = [float(request[name][0]) for name in ("first", "stop", "low", "high")]
            counts.append(window)
            expect(page.get_by_role("status").filter(has_text="Stored spectrum")).to_be_visible()
            loaded += len(tiles)
            for tile in tiles:
                t0, t1, f0, f1 = window
                a = tile["first_row_second"] - tile["row_seconds"] / 2
                b = a + tile["rows"] * tile["row_seconds"]
                f = tile["low_hz"] - tile["bin_hz"] / 2
                g = f + tile["columns"] * tile["bin_hz"]
                assert a < t1 and b > t0 and f < f1 and g > f0, (tile, window)
        finally:
            page.remove_listener("response", observed)
    assert len({one[0] for one in counts}) == len(counts), counts
    assert loaded, "scrolling did not fetch any uncached tiles"


def _shift_wheel(page: Page, recording: str) -> None:
    plot = page.get_by_role("group", name="Waterfall", exact=True)
    plot.hover()
    params = _params(page)
    span = float(params["high"][0]) - float(params["low"][0])
    for delta, expected in ((-120, span / 1.5), (120, span)):
        with page.expect_response(
            lambda reply: urlsplit(reply.url).path.endswith(f"/{recording}/overlay")
        ) as seen:
            page.keyboard.down("Shift")
            try:
                page.mouse.wheel(delta, 0)
            finally:
                page.keyboard.up("Shift")
        asked = parse_qs(urlsplit(seen.value.url).query)
        width = float(asked["high"][0]) - float(asked["low"][0])
        assert abs(width - expected) < 0.01, "horizontal Shift+wheel zoomed in the wrong direction"


def _with_media(page: Page, viewer: Viewer, recording: str, key: str, secret: str) -> None:
    page.goto(f"{viewer.url}#/recordings?recording={recording}")
    with page.expect_response(lambda reply: f"/{recording}/clip-areas?" in reply.url) as coverage:
        page.get_by_role("link", name="See its spectrum").click()
    offered = coverage.value.json()
    assert offered["complete"]
    assert [(one["first"], one["samples"]) for one in offered["clips"]] == [
        (19 * RATE, 3 * RATE),
        (25 * RATE, 3 * RATE),
    ]
    expect(page.get_by_role("status").filter(has_text="Stored spectrum")).to_be_visible()
    expect(page.get_by_text(f"{DENSE + 3:,} item starts in this view", exact=False)).to_be_visible()
    assert _pixels(page)[3] == 255
    _shot(page, viewer, "stored")
    _scroll(page, viewer, recording)
    _shift_wheel(page, recording)

    page.goto("about:blank")
    page.goto(f"{viewer.url}#/workbench?recording={recording}&key={key}")
    table = page.get_by_role("table", name="Visible items")
    expect(table).to_contain_text("Start only")
    table.get_by_role("button", name=re.compile(r"^3 .+ control frames at")).click()
    folded = page.get_by_role("list", name="Folded control frames")
    expect(folded.get_by_role("button")).to_have_count(3)
    expect(folded.get_by_role("button").first).to_be_focused()
    plot = page.get_by_role("group", name="Waterfall", exact=True)
    bounds = plot.bounding_box()
    assert bounds
    x, y = bounds["x"] + bounds["width"] / 2, bounds["y"] + bounds["height"] / 2
    page.mouse.move(x, y)
    expect(
        page.get_by_role("list", name="Items under the pointer").get_by_role("listitem")
    ).to_have_count(2)
    page.mouse.click(x, y)
    expect(page.get_by_role("list", name="Items here").get_by_role("button")).to_have_count(2)
    expect(table.get_by_role("link", name="Example radio EX-W1")).to_have_attribute(
        "href", "#/identity?id=example-radio%3A%3AEX-W1"
    )
    page.get_by_label("Type", exact=True).select_option("example-other")
    expect(table.get_by_role("row")).to_have_count(2)
    expect(table).to_contain_text("Failed")
    page.get_by_label("Check", exact=True).select_option("passed")
    expect(page.get_by_text("No items in this view.")).to_be_visible()
    page.reload()
    expect(page.get_by_label("Type", exact=True)).to_have_value("example-other")
    expect(page.get_by_label("Check", exact=True)).to_have_value("passed")
    expect(page.get_by_text("No items in this view.")).to_be_visible()
    page.get_by_label("Type", exact=True).select_option("")
    page.get_by_label("Identity", exact=True).fill(IDENTITY)
    page.get_by_label("Identity", exact=True).press("Enter")
    expect(table.get_by_role("row")).to_have_count(2)
    expect(table.get_by_role("link", name="Example radio EX-W1")).to_be_visible()
    page.get_by_label("Identity", exact=True).fill("")
    page.get_by_label("Identity", exact=True).press("Enter")
    page.get_by_label("Control frames", exact=True).select_option("show")
    expect(table.get_by_role("button", name=re.compile("control at"))).to_have_count(3)

    expect(page.get_by_label("Averaging")).to_be_disabled()
    page.get_by_role("button", name="Open raw clip").click()
    expect(page.get_by_role("status").filter(has_text="Raw samples")).to_be_visible()
    expect(page.get_by_label("Averaging")).to_be_enabled()
    # The generated carrier is 1,650 Hz below the middle of this 12 kHz raw picture.
    carrier = 362
    old = _pixels(page, carrier)
    page.get_by_label("Colours").select_option("Amber")
    assert _pixels(page, carrier) != old
    before = _pixels(page, carrier)
    page.get_by_role("slider", name="Contrast").press("End")
    assert _pixels(page, carrier) != before
    before = _pixels(page, carrier)
    page.get_by_role("slider", name="Brightest").press("End")
    assert _pixels(page, carrier) != before
    with page.expect_response(
        lambda reply: "/redraw?" in reply.url and "average=5" in reply.url
    ) as redrawn:
        page.get_by_label("Averaging").select_option("5")
    assert redrawn.value.json()["settings"]["average"] == 5
    expect(page.get_by_role("status").filter(has_text="Raw samples")).to_be_visible()
    _shot(page, viewer, "raw")
    _pan_to_clip(page, viewer, plot, recording, offered["clips"][1]["clip"])
    _round_trip(page, plot)
    _one_hz(page, viewer, recording)

    page.goto("about:blank")
    page.goto(f"{viewer.url}#/workbench?recording={recording}&key={secret}")
    expect(page.get_by_role("status").filter(has_text="Stored spectrum")).to_be_visible()
    expect(page.get_by_label("Averaging")).to_be_disabled()
    expect(page.get_by_role("button", name="Open raw clip")).not_to_be_visible()
    expect(page.get_by_text("It is encrypted", exact=False).first).to_be_visible()
    expect(table.get_by_role("cell", name="4 s", exact=True)).to_be_visible()

    redraws = []

    def redraw(request):
        if urlsplit(request.url).path.endswith("/redraw"):
            redraws.append(request.url)

    page.on("request", redraw)
    try:
        first, length = 20 * RATE + 960, 1_920
        _linked_interval(page, viewer, recording, key, first, length, RATE)
        expect(page.get_by_role("status").filter(has_text="Raw samples")).to_be_visible()
        [clear] = redraws
        query = parse_qs(urlsplit(clear).query)
        assert urlsplit(clear).path == f"/api/v1/items/{key}/redraw"
        assert (query["first"], query["samples"]) == ([str(first)], [str(length)])
        redraws.clear()
        _linked_interval(page, viewer, recording, secret, 40 * RATE, length, RATE)
        expect(page.get_by_role("status").filter(has_text="Stored spectrum")).to_be_visible()
        expect(page.get_by_role("button", name="Open raw clip")).not_to_be_visible()
        expect(page.get_by_label("Averaging")).to_be_disabled()
        assert not redraws
    finally:
        page.remove_listener("request", redraw)

    page.goto(
        f"{viewer.url}#/workbench?recording={recording}&key={key}&first={DURATION * RATE}&samples=1"
    )
    expect(page.get_by_text("That sample range is outside this recording.")).to_be_visible()
    _item_shape(page, viewer, recording, secret)
    _missing(page, viewer, recording)


def _round_trip(page: Page, plot: Locator) -> None:
    """A raw zoom survives a reload and both directions of the Measure link."""
    with page.expect_response(lambda r: "/redraw?" in r.url):
        plot.press("=")
    with page.expect_response(lambda r: "/redraw?" in r.url) as zoom:
        plot.press("ArrowDown")
    expect(page.get_by_role("status").filter(has_text="Raw samples")).to_be_visible()
    params = parse_qs(urlsplit(zoom.value.url).query)
    for action in ("reload", "measure"):
        if action == "measure":
            page.get_by_role("link", name="Measure this range").click()
            expect(page.get_by_role("region", name="Signal A").locator("canvas")).to_be_visible()
        with page.expect_response(lambda r: "/redraw?" in r.url) as restored:
            if action == "reload":
                page.reload()
            else:
                page.get_by_role("region", name="Signal A").get_by_role(
                    "link", name="Workbench"
                ).click()
        expect(page.get_by_role("status").filter(has_text="Raw samples")).to_be_visible()
        current = parse_qs(urlsplit(restored.value.url).query)
        for key in ("first", "samples", "clip", "average", "low", "high"):
            assert current[key] == params[key]
        expect(page.get_by_label("Colours")).to_have_value("Amber")
        expect(page.get_by_label("Averaging")).to_have_value("5")
        expect(page.get_by_label("Control frames", exact=True)).to_have_value("show")
        expect(page.get_by_label("Check", exact=True)).to_have_value("passed")
    page.goto(page.url + "&low=1")
    expect(page.get_by_text("Give a frequency range inside this recording.")).to_be_visible()


def _one_hz(page: Page, viewer: Viewer, recording: str) -> None:
    # The second cut has a generated carrier 1,650 Hz above centre. Start with a
    # fractional 1 Hz view, like the one reached when manual zoom hits its limit.
    low = CENTRE + 1650
    picture = {"palette": "Grey", "floor": -130, "ceiling": -50}
    query = {
        "recording": recording,
        "first": 26 * RATE,
        "samples": RATE // 2,
        "low": low + 0.2,
        "high": low + 1.2,
        **picture,
    }
    page.goto(f"{viewer.url}#/workbench?{urlencode(query)}")
    measure = page.get_by_role("link", name="Measure this range")
    expect(measure).to_be_visible()
    _shot(page, viewer, "one-hz")
    href = measure.get_attribute("href") or ""
    settings = parse_qs(urlsplit(href).fragment.partition("?")[2])
    assert [int(settings[name][0]) for name in ("low", "high")] == [low, low + 1], (
        "a fractional 1 Hz Workbench span became a zero-width Measure link"
    )
    measure.click()
    panel = page.get_by_role("region", name="Signal A")

    def pixel() -> list[int]:
        expect(panel.get_by_label("Width (Hz)")).to_have_value("1")
        until(
            page,
            """() => {
          const canvas = document.querySelector('main canvas');
          return canvas?.getContext('2d').getImageData(500, 110, 1, 1).data[3] === 255;
        }""",
        )
        return _pixels(page, 500)[:3]

    grey = pixel()
    assert max(grey) - min(grey) < 8, "Measure ignored the Workbench palette"
    _shot(page, viewer, "measure-one-hz")
    for name, value in (("floor", -80), ("ceiling", 0)):
        page.goto(f"{viewer.url}#/measure?{urlencode({**settings, name: value}, doseq=True)}")
        assert sum(pixel()) < sum(grey), f"Measure ignored the Workbench {name}"
    page.goto(viewer.url + href)
    assert pixel() == grey
    panel.get_by_role("link", name="Workbench").click()
    expect(page.get_by_role("link", name="Measure this range")).to_be_visible()
    assert [int(float(_params(page)[name][0])) for name in ("low", "high")] == [low, low + 1]
    expect(page.get_by_label("Colours")).to_have_value("Grey")
    for label, value in (("Darkest", "-130"), ("Brightest", "-50")):
        expect(page.get_by_role("slider", name=label)).to_have_value(value)


def _missing(page: Page, viewer: Viewer, recording: str) -> None:
    """A recording without a set can lead back to a working spectrum."""
    [(other, key)] = viewer.pg.execute(
        """SELECT r.uid,e.event_key FROM recording r JOIN event e ON r.id=e.recording_id
        WHERE e.kind='signal' AND r.uid<>%s LIMIT 1""",
        (recording,),
    ).fetchall()
    viewer.expected.add(f"404 for /api/v1/recordings/{other.hex}/spectrum")
    viewer.pg.execute("UPDATE recording SET start='2030-01-01' WHERE uid=%s", (recording,))
    with page.expect_response(lambda r: r.url.endswith("/spectrum")) as reply:
        page.goto(f"{viewer.url}#/workbench?recording={other.hex}&key={key}")
    reason = reply.value.json()["error"]["message"]
    expect(page.get_by_role("button", name=re.compile("Unknown signal at"))).to_be_visible()
    find = page.get_by_role("button", name="Find another spectrum")
    expect(find).to_be_visible()
    text = page.locator("main").inner_text()
    assert text.count(reason) == 1, text
    page.get_by_role("button", name="Everything").click()
    page.get_by_label("Identity", exact=True).fill("example-radio::EX-NONE")
    page.get_by_label("Identity", exact=True).press("Enter")
    expect(page.get_by_text("No items in this view.")).to_be_visible()
    find.click()
    expect(page.get_by_role("status").filter(has_text="Stored spectrum")).to_be_visible()
    assert _params(page)["recording"] == [recording]


def _item_shape(page: Page, viewer: Viewer, recording: str, key: str) -> None:
    """The same item has one duration in the workbench and in its details."""
    viewer.pg.execute(
        """UPDATE event SET encrypted=false, fields=coalesce(fields,'{}'::jsonb)
            || '{"time_basis":"range"}'::jsonb WHERE event_key=%s""",
        (key,),
    )
    page.goto("about:blank")
    with (
        page.expect_response(lambda r: urlsplit(r.url).path.endswith("/overlay-source")) as source,
        page.expect_response(lambda r: urlsplit(r.url).path.endswith("/overlay")) as overlay,
    ):
        page.goto(f"{viewer.url}#/workbench?recording={recording}&key={key}")
    expect(page.get_by_role("status").filter(has_text="Stored spectrum")).to_be_visible()
    expect(page.get_by_role("button", name="Open raw clip")).not_to_be_visible()
    expect(page.get_by_label("Averaging")).to_be_disabled()
    anchor = source.value.json()["item"]
    [plotted] = [item for item in overlay.value.json()["items"] if item["key"] == key]
    with page.expect_response(lambda r: urlsplit(r.url).path == f"/api/v1/items/{key}") as detail:
        page.get_by_role("table", name="Visible items").get_by_role(
            "button", name=re.compile(r"call at 40 s")
        ).click()
    [length] = [part["value"] for part in detail.value.json()["heard"] if part["name"] == "seconds"]
    assert length is None
    assert (anchor["seconds"], plotted["seconds"]) == (length, length), (
        "workbench timing differs from item details"
    )


def _pan_to_clip(page: Page, viewer: Viewer, plot: Locator, recording: str, clip: str) -> None:
    """Panning away from the item visits another cut through the recording's sample policy."""
    redraws = []

    def redrawn(reply):
        if urlsplit(reply.url).path.endswith("/redraw"):
            redraws.append(reply)

    page.on("response", redrawn)
    try:
        plot.hover()
        page.mouse.wheel(0, 1700)
        expect(page.get_by_text("25 s to 28 s", exact=False)).to_be_visible()
        expect(
            page.get_by_role("status").filter(has_text="Raw samples"),
            "panning away from the item did not discover the second raw clip",
        ).to_be_visible()
        [reply] = redraws
        assert urlsplit(reply.url).path == f"/api/v1/recordings/{recording}/redraw"
        assert reply.json()["clip"] == clip
        edge = plot.locator("rect.wb-raw-edge")
        assert abs(float(edge.get_attribute("y") or "inf")) < 1
        assert float(edge.get_attribute("height") or "0") > 0
    finally:
        page.remove_listener("response", redrawn)
    _shot(page, viewer, "second-clip")


def check(page: Page, viewer: Viewer) -> None:
    key, recording = _message(page, viewer)
    page.locator("#panel").get_by_role("link", name="See the signal").click()
    _opened(page, key, recording)
    # Same sample indices and fragment shape as a missing-line link from Pictures.
    _linked_interval(page, viewer, recording, key, 25_000_000, 32_000, EVENING_RATE)
    expect(page.get_by_text("10.417 s to 10.43 s", exact=False)).to_be_visible()
    page.get_by_role("button", name="Everything").click()
    page.get_by_role("button", name="Back to the linked range").click()
    expect(page.get_by_text("10.417 s to 10.43 s", exact=False)).to_be_visible()
    _shot(page, viewer, "linked-range")
    browser = page.context.browser
    assert browser
    with with_spectrum(viewer) as (configured, recording, key, secret):
        _run(
            lambda other, env: _with_media(other, env, recording, key, secret),
            "check",
            browser,
            configured,
            None,
        )
