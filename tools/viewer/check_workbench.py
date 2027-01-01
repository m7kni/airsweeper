"""Open an invented message, then explore a dense recording and its stored and raw pictures."""

from __future__ import annotations

import json
import os
import re
from itertools import combinations
from pathlib import Path
from struct import unpack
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
    expect(average).to_be_hidden()
    expect(page.get_by_text("No clip storage is set up.", exact=False)).to_be_visible()
    viewer.tab_to(page, plot)
    for key_name, tool in (("z", "Zoom box"), ("r", "Reference"), ("m", "Move")):
        page.keyboard.press(key_name)
        expect(page.get_by_role("button", name=tool, exact=True)).to_have_attribute(
            "aria-pressed", "true"
        )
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
    _bands(page, viewer, recording)
    page.evaluate("window.scrollTo(0, 0)")


def _bands(page: Page, viewer: Viewer, recording: str) -> None:
    # An invented capture spanning 4 to 44 MHz covers amateur bands and frequencies
    # far below the scope of this band plan. No media has to be regenerated.
    viewer.pg.execute(
        "UPDATE recording SET centre_hz=24000000,rate=40000000,setup='{}' WHERE uid=%s",
        (recording,),
    )
    page.goto(f"{viewer.url}#/workbench?recording={recording}")
    toggle = page.get_by_role("checkbox", name="UK band plan")
    plan = page.get_by_role("table", name="UK band plan")
    expect(plan).to_be_hidden()
    viewer.tab_to(page, toggle)
    page.keyboard.press("Space")
    expect(plan, "UK band plan has no accessible frequency table").to_be_visible()
    ten = plan.get_by_role("row").filter(has_text="Amateur 10 m")
    expect(ten).to_contain_text(re.compile(r"28\.0+ MHz to 29\.70* MHz"))
    _shot(page, viewer, "bands")

    plot = page.get_by_role("group", name="Waterfall", exact=True)
    viewer.tab_to(page, plot)
    # Zoom to a 20 MHz span, pan left to that edge, then zoom in again (9 to 19 MHz).
    page.keyboard.press("+")
    for _ in range(3):
        page.keyboard.press("ArrowLeft")
    page.keyboard.press("+")
    expect(plan).to_be_hidden()
    empty = page.get_by_text("No UK band plan entries in this frequency range.")
    expect(empty).to_be_visible()
    everything = page.get_by_role("button", name="Everything", exact=True)
    viewer.tab_to(page, everything)
    page.keyboard.press("Enter")
    expect(ten).to_be_visible()
    expect(empty).to_be_hidden()
    viewer.tab_to(page, toggle)
    page.keyboard.press("Space")
    expect(plan).to_be_hidden()
    expect(empty).to_be_hidden()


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


def _tile_colours(page: Page) -> None:
    """Compare a narrow edge tile before and after losing the real WebGL context."""
    result = page.evaluate("""async () => {
      const { profile, spectrumSlice } = await import('/core/spectrum-slice.js');
      const { painter, WIDTH, HEIGHT } = await import('/core/waterfall.js');
      const canvas = document.createElement('canvas');
      canvas.width = WIDTH;
      canvas.height = HEIGHT;
      const paint = painter(canvas), ctx = canvas.getContext('2d');
      const tile = {bytes: Uint8Array.of(0, 50, 100, 150, 200, 250), about: {
        rows: 2, columns: 3, low_hz: 1, bin_hz: 2, first_row_second: 1, row_seconds: 2,
        level_low: -125, level_step: 0.5
      }};
      const view = {f0: 0, f1: 8, t0: 0, t1: 4};
      const slice = spectrumSlice(null);
      slice.draw(view, [tile], {palette: 'Grey', floor: -125, ceiling: 0, contrast: 1});
      slice.point(250, 110, true);
      slice.point(300, 330);
      const markers = slice.reference.getAttribute('d');
      const scaled = document.createElement('canvas');
      const ratio = Object.getOwnPropertyDescriptor(window, 'devicePixelRatio');
      Object.defineProperty(window, 'devicePixelRatio', {value: 2, configurable: true});
      try { painter(scaled); } finally {
        if (ratio) Object.defineProperty(window, 'devicePixelRatio', ratio);
        else delete window.devicePixelRatio;
      }
      function draw(settings) {
        paint(null);
        paint(tile, view, settings);
        return [110, 330].flatMap(y => [125, 375, 625, 875].flatMap(x =>
          [...ctx.getImageData(x, y, 1, 1).data]));
      }
      const settings = [
        {palette: 'Grey', floor: -125, ceiling: 0, contrast: 1},
        {palette: 'Grey', floor: -110, ceiling: -30, contrast: 2},
        ...['Amber', 'Turbo', 'Magma', 'Plasma'].map(palette =>
          ({palette, floor: -110, ceiling: -30, contrast: 2}))
      ];
      const proto = WebGL2RenderingContext.prototype, upload = proto.texImage2D;
      const uploads = [];
      let context, before;
      const sources = [], copy = ctx.drawImage.bind(ctx);
      ctx.drawImage = (source, ...args) => {
        sources.push(source === context?.canvas ? 'gpu' : 'cpu');
        copy(source, ...args);
      };
      try {
        proto.texImage2D = function(...args) {
          if (args[2] === this.R8) {
            uploads.push(args.slice(3, 5));
            context = this;
          }
          return upload.apply(this, args);
        };
        before = settings.map(draw);
      } finally {
        proto.texImage2D = upload;
      }
      if (!context) throw Error('No WebGL2 R8 tile upload');
      context.getExtension('WEBGL_lose_context').loseContext();
      return {uploads, before, after: settings.map(draw), sources, markers,
        scale: [scaled.width, scaled.height, scaled.getContext('2d').getTransform().a],
        column: profile([tile], view)[0]};
    }""")
    assert result["scale"] == [2000, 880, 2]
    assert result["column"]["peak"] == -50
    assert abs(result["column"]["mean"] + 53.0103) < 0.001
    ticks = [float(n) for n in re.findall(r"M([\d.]+) 0V", result["markers"])]
    assert sorted(round(n) for n in ticks) == [150, 200, 250, 350, 500, 750]
    assert result["sources"] == ["gpu"] * 6 + ["cpu"] * 6
    assert result["uploads"] == [[3, 2]]
    original, adjusted, amber, turbo, magma, plasma = result["before"]
    assert len({tuple(row) for row in (adjusted, amber, turbo, magma, plasma)}) == 5
    assert original[::4] == [13, 59, 106, 0, 152, 199, 245, 0]
    assert original[3::4] == [255, 255, 255, 0] * 2
    assert original != adjusted != amber
    for gpu, cpu in zip(result["before"], result["after"], strict=True):
        assert all(abs(a - b) <= 2 for a, b in zip(gpu, cpu, strict=True)), (gpu, cpu)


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


def _identity_targets(page: Page, table: Locator) -> None:
    cell = table.get_by_role("cell").filter(
        has=page.get_by_role("link", name="Example radio EX-W1", exact=True)
    )
    links = cell.get_by_role("link")
    expect(links).to_have_count(7)
    size = page.viewport_size
    assert size
    undersized = {}
    try:
        for width, height in ((1280, 800), (375, 667)):
            page.set_viewport_size({"width": width, "height": height})
            boxes = links.evaluate_all(
                "nodes => nodes.map(n => n.getBoundingClientRect().toJSON())"
            )
            assert min(b["bottom"] for b in boxes) <= max(b["top"] for b in boxes), (
                f"Identity links did not wrap at {width}px"
            )
            for a, b in combinations(boxes, 2):
                assert not (
                    max(a["left"], b["left"]) < min(a["right"], b["right"])
                    and max(a["top"], b["top"]) < min(a["bottom"], b["bottom"])
                ), f"Identity links overlap at {width}px: {a}, {b}"
            small = [(b["width"], b["height"]) for b in boxes if min(b["width"], b["height"]) < 24]
            if small:
                undersized[width] = small
    finally:
        page.set_viewport_size(size)
    assert not undersized, f"Workbench identity targets below 24x24 CSS px: {undersized}"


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
    expect(page.get_by_text("48000 samples missing", exact=False)).to_be_visible()
    page.get_by_label("UK band plan").check()
    expect(page.locator(".wb-plot svg").get_by_text("Satellites", exact=True)).to_be_visible()
    page.get_by_role("group", name="Waterfall", exact=True).hover()
    expect(page.get_by_text(re.compile(r"MHz · Δf .*Z · .*dBFS"))).to_be_visible()
    profile = page.get_by_role("img", name="Visible spectrum mean and peak hold")
    expect(profile.locator("path").first).to_have_attribute("d", re.compile("L"))
    waterfall = page.get_by_role("group", name="Waterfall", exact=True)
    waterfall.press("r")
    expect(page.get_by_role("button", name="Reference", exact=True)).to_have_attribute(
        "aria-pressed", "true"
    )
    box = waterfall.bounding_box()
    assert box
    waterfall.click(position={"x": box["width"] / 2, "y": box["height"] / 2})
    waterfall.hover(position={"x": box["width"] * 0.6, "y": box["height"] * 0.75})
    expect(page.get_by_role("group", name="Pointer reading", exact=True)).to_be_visible()
    reading = page.get_by_label("Pointer reading").inner_text()
    delta = re.search(r"Δf ([\d.]+) Hz .*Δt ([\d.]+) s", reading)
    assert delta, reading
    assert abs(float(delta[1]) - RATE / 10) <= 2 * RATE / box["width"]
    assert abs(float(delta[2]) - DURATION / 4) <= 2 * DURATION / box["height"]
    _shot(page, viewer, "stored")
    waterfall.press("Space")
    waterfall.press("ArrowRight")
    waterfall.press("ArrowDown")
    expect(page.get_by_label("Pointer reading")).to_contain_text("Δf 96.0 Hz")
    expect(page.get_by_label("Pointer reading")).to_contain_text("Δt 16.36364 s")
    with page.expect_download() as download:
        page.get_by_role("button", name="Download waterfall PNG").click()
    assert download.value.suggested_filename == "waterfall.png"
    png = download.value.path().read_bytes()
    assert png.startswith(b"\x89PNG\r\n\x1a\n") and len(png) > 1024
    dimensions = page.locator("main canvas").evaluate("c => [c.width, c.height]")
    assert unpack(">II", png[16:24]) == tuple(dimensions)
    page.get_by_role("button", name="Move", exact=True).click()
    _scroll(page, viewer, recording)
    _shift_wheel(page, recording)
    for axis, unchanged in (("Time", ("low", "high")), ("Frequency", ("first", "samples"))):
        before_zoom = _params(page)
        page.get_by_label("Zoom axis").select_option(axis)
        page.get_by_role("button", name="Zoom in", exact=True).click()
        after_zoom = _params(page)
        assert all(before_zoom[k] == after_zoom[k] for k in unchanged)
        if axis == "Time":
            assert int(after_zoom["samples"][0]) < int(before_zoom["samples"][0])
        else:
            assert float(after_zoom["low"][0]) > float(before_zoom["low"][0])
    _tile_colours(page)

    # Mix long and short invented labels so links wrap at both widths without all going multiline.
    viewer.pg.execute(
        """WITH parties AS (
            INSERT INTO party(scheme,value)
            SELECT 'example-radio','EX-W'||i||' test classroom station' FROM generate_series(2,5) s(i)
            UNION ALL SELECT 'sensor','A' UNION ALL SELECT 'sensor','B'
            RETURNING id)
        INSERT INTO event_party(event_id,party_id,role,t)
        SELECT e.id,p.id,'sender',e.t FROM event e,parties p WHERE e.event_key=%s""",
        (key,),
    )
    page.goto("about:blank")
    page.goto(f"{viewer.url}#/workbench?recording={recording}&key={key}")
    table = page.get_by_role("table", name="Visible items")
    expect(table).to_contain_text("Start only")
    _identity_targets(page, table)
    table.get_by_role("button", name=re.compile(r"^3 .+ control frames at")).click()
    folded = page.get_by_role("list", name="Folded control frames")
    expect(folded.get_by_role("button")).to_have_count(3)
    expect(folded.get_by_role("button").first).to_be_focused()
    plot = page.get_by_role("group", name="Waterfall", exact=True)
    # Focusing a folded frame can scroll the centre of the plot off screen.
    plot.hover()
    expect(
        page.get_by_role("list", name="Items under the pointer").get_by_role("listitem")
    ).to_have_count(2)
    plot.click()
    expect(page.get_by_role("list", name="Items here").get_by_role("button")).to_have_count(2)
    failures = []
    try:
        _hover_card(page, viewer, plot)
    except AssertionError as error:
        failures.append(error)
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
    identity = page.get_by_label("Identity", exact=True)
    identity.fill("")
    identity.press("r")
    expect(identity).to_have_value("r")
    expect(page.get_by_role("button", name="Move", exact=True)).to_have_attribute(
        "aria-pressed", "true"
    )
    expect(
        identity.locator("xpath=following::datalist[1]/option[@value='Example radio EX-W1']")
    ).to_have_count(1)
    identity.fill("Example radio EX-W1")
    identity.press("Enter")
    assert _params(page)["id"] == [IDENTITY]
    expect(table.get_by_role("row")).to_have_count(2)
    expect(table.get_by_role("link", name="Example radio EX-W1")).to_be_visible()
    page.get_by_label("Identity", exact=True).fill("")
    page.get_by_label("Identity", exact=True).press("Enter")
    page.get_by_label("Control frames", exact=True).select_option("show")
    expect(table.get_by_role("button", name=re.compile("control at"))).to_have_count(3)

    average = page.get_by_label("Averaging")
    expect(average).to_be_disabled()
    expect(average).to_be_hidden()
    page.get_by_text("Picture settings", exact=True).click()
    expect(average).to_be_visible()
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
    for label, value in (("Window", "blackman"), ("FFT size", "1024"), ("Overlap", "0.25")):
        with page.expect_response(lambda r: "/redraw?" in r.url) as drawing:
            page.get_by_label(label, exact=True).select_option(value)
        expect(page.get_by_role("status").filter(has_text="Raw samples")).to_be_visible()
    chosen = drawing.value.json()["settings"]
    assert (chosen["window"], chosen["size"], chosen["overlap"]) == ("blackman", 1024, 0.25)
    plot.press("a")
    assert int(page.get_by_role("slider", name="Brightest").input_value()) < 20
    plot.press("r")
    box = plot.bounding_box()
    assert box
    plot.hover(position={"x": box["width"] * carrier / 1000, "y": box["height"] / 2})
    widths = page.get_by_text(
        re.compile(r"Peak widths at cursor: \u22123 dB [\d.]+ Hz · \u221220 dB [\d.]+ Hz")
    )
    expect(widths).to_be_visible()
    narrow, wide = map(float, re.findall(r"([\d.]+) Hz", widths.inner_text()))
    assert 0 < narrow < wide < 1000, widths.inner_text()
    plot.press("m")
    _shot(page, viewer, "raw")
    page.get_by_text("Inspect samples").click()
    expect(page.get_by_role("img", name="IQ constellation")).to_be_visible()
    expect(page.get_by_role("img", name="Amplitude")).to_be_visible()
    with (
        page.expect_download() as download,
        page.expect_response(lambda r: "/cut.tar?" in r.url) as cut,
    ):
        page.get_by_role("button", name="Download visible range").click()
    assert download.value.suggested_filename == "cut.tar"
    selection = parse_qs(urlsplit(cut.value.url).query)
    for field in ("first", "samples", "low", "high"):
        assert selection[field] == _params(page)[field]
    page.get_by_label("Listen mode").select_option("CW")
    page.get_by_role("button", name="Listen to clip").click()
    expect(page.get_by_text("CW preview", exact=False)).to_be_visible()
    _shot(page, viewer, "samples")
    page.get_by_role("button", name="Stop clip").click()
    page.get_by_text("Inspect samples").click()
    try:
        _inspection_status(page)
    except AssertionError as error:
        failures.append(error)
    if failures:
        raise ExceptionGroup("Workbench accessibility", failures)
    _pan_to_clip(page, viewer, plot, recording, offered["clips"][1]["clip"])
    _round_trip(page, plot)
    # A recording bookmark has a clip and frequency but no item.
    linked = urlencode(
        {
            "recording": recording,
            "first": 26 * RATE,
            "samples": RATE // 2,
            "clip": offered["clips"][1]["clip"],
            "frequency": CENTRE,
            "low": CENTRE - 6000,
            "high": CENTRE + 6000,
        }
    )
    page.goto(f"{viewer.url}#/workbench?{linked}")
    expect(page.get_by_role("status").filter(has_text="Raw samples")).to_be_visible()
    page.get_by_text("Inspect samples").click()
    expect(
        page.get_by_role("img", name="IQ constellation"),
        "the recording bookmark did not load its samples",
    ).to_be_visible()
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


def _hover_card(page: Page, viewer: Viewer, plot: Locator) -> None:
    plot.hover()
    card = page.get_by_role("list", name="Items under the pointer")
    expect(card).to_be_visible()
    page.keyboard.press("Escape")
    assert card.is_hidden(), "Escape did not dismiss the Workbench hover card"
    box = plot.bounding_box()
    assert box
    plot.hover(position={"x": box["width"] / 2 + 1, "y": box["height"] / 2})
    expect(card).to_be_hidden()  # moving a pixel within the same hit must not reopen it
    plot.hover(position={"x": box["width"] / 4, "y": box["height"] / 2})
    plot.hover()
    expect(card).to_be_visible()
    page.clock.install()
    card.hover()
    page.clock.fast_forward(1000)
    assert card.evaluate("el => el.matches(':hover')"), "the pointer could not enter the hover card"
    plot_box, card_box = plot.bounding_box(), card.bounding_box()
    assert plot_box and card_box
    assert card_box["y"] >= plot_box["y"] + plot_box["height"], "the hover card covers the plot"
    expect(card).to_be_visible()
    _shot(page, viewer, "hover")
    page.get_by_role("heading", name="Signal workbench", exact=True).hover()
    page.clock.fast_forward(1000)
    expect(card).to_be_hidden()

    # The card must not cover the plot: the same visible mark remains clickable.
    plot.hover()
    plot.click()
    picked = page.get_by_role("list", name="Items here")
    expect(picked.get_by_role("button")).to_have_count(2)
    picked.get_by_role("button").first.click()
    panel = page.locator("#panel")
    expect(panel).to_be_visible()
    plot.hover()
    expect(card).to_be_visible()
    page.keyboard.press("Escape")
    expect(card).to_be_hidden()
    expect(panel).to_be_visible()
    page.keyboard.press("Escape")
    expect(panel).to_be_hidden()
    plot.hover(position={"x": box["width"] / 4, "y": box["height"] / 2})
    plot.hover()
    expect(card).to_be_visible()
    page.keyboard.press("?")
    modal = page.get_by_role("dialog", name="Keyboard shortcuts", exact=True)
    expect(modal).to_be_visible()
    expect(card).to_be_hidden()
    page.keyboard.press("Escape")
    expect(modal, "the Workbench hover card took Escape from a modal").to_be_hidden()

    marks = page.get_by_role("table", name="Visible items")
    reset = page.get_by_role("button", name="Back to the item", exact=True)
    for tool in ("Move", "Zoom box"):
        page.get_by_role("button", name=tool, exact=True).click()
        expect(marks).to_be_visible()
        plot.hover()
        box = plot.bounding_box()
        assert box
        before = page.locator(".wb-window").inner_text()
        page.mouse.down()
        page.mouse.move(box["x"] + box["width"] * 0.8, box["y"] + box["height"] * 0.8, steps=4)
        page.mouse.up()
        expect(card).to_be_hidden()
        expect(page.locator(".wb-window")).not_to_have_text(before)
        reset.click()
    page.get_by_role("button", name="Move", exact=True).click()
    expect(marks).to_be_visible()


def _inspection_status(page: Page) -> None:
    summary = page.get_by_text("Inspect samples", exact=True)
    summary.evaluate(
        "el => window.inspectStatuses = [...el.parentElement.querySelectorAll('[role=status]')]"
    )
    summary.click()
    chart = page.get_by_role("img", name="Amplitude")
    expect(chart).to_be_visible()
    expect(chart.locator("xpath=ancestor::*[@role='status']")).to_have_count(0)
    low = page.get_by_role("slider", name="Lower Hz")
    low.press("End")
    validation = page.get_by_role("status").filter(has_text="Check the time, band and eye rate.")
    expect(validation, "inspection validation has no persistent status region").to_be_visible()
    assert validation.evaluate("el => window.inspectStatuses.includes(el)")
    listen = page.get_by_role("button", name="Listen to clip")
    listen.click()
    preview = page.get_by_role("status").filter(has_text="Check the cursor range.")
    expect(preview).to_be_visible()
    assert preview.evaluate("el => window.inspectStatuses.includes(el) && !el.children.length")

    # Freeze the debounce long enough to observe progress before the real trace returns.
    page.clock.install()
    low.press("Home")
    measuring = page.get_by_role("status").filter(has_text="Measuring…")
    expect(measuring).to_be_visible()
    assert measuring.evaluate("el => window.inspectStatuses.includes(el) && !el.children.length")
    expect(validation).to_be_hidden()
    page.clock.run_for(200)
    expect(chart).to_be_visible()
    expect(measuring).to_be_hidden()
    expect(listen.locator("xpath=ancestor::*[@role='status']")).to_have_count(0)

    # A synchronous worker setup failure must also be reported, not silently dropped.
    page.evaluate("""() => {
      const Native = window.Worker;
      window.Worker = class extends Native {
        constructor(url, options) {
          if (['/listen-worker.js', '/iq-worker.js'].some(name => url.pathname.endsWith(name))) {
            throw Error('Invented worker setup failure.');
          }
          super(url, options);
        }
      };
      window.restoreWorker = () => { window.Worker = Native; };
    }""")
    try:
        listen.click()
        failed = page.get_by_role("status").filter(has_text="Invented worker setup failure.")
        expect(failed).to_be_visible()
        assert failed.evaluate("el => window.inspectStatuses.includes(el)")
        summary.click()
        until(
            page,
            "window.inspectStatuses.every(el => !el.textContent || el.textContent.includes('Invented'))",
        )
        summary.click()
        iq_error = page.get_by_role("status").filter(has_text="Could not start the samples worker.")
        expect(iq_error).to_be_visible()
        assert iq_error.evaluate("el => window.inspectStatuses.includes(el)")
        expect(chart).to_be_visible()  # an IQ failure does not take the trace down
    finally:
        page.evaluate("window.restoreWorker()")
    summary.click()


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
        for key in (
            "first",
            "samples",
            "clip",
            "average",
            "low",
            "high",
            "size",
            "overlap",
            "window",
        ):
            assert current[key] == params[key]
        expect(page.get_by_label("Colours")).to_be_visible()  # open preference survives navigation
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
    # The readable picture is behind more recent entries, including a full filtered page
    # of catalogued spectra without usable recording bounds and one missing file.
    viewer.pg.execute(
        "UPDATE recording SET start='2020-01-01',radio='EX-Archive' WHERE uid=%s", (recording,)
    )
    viewer.pg.execute(
        """WITH newer AS (
            INSERT INTO recording (uid,path,radio,start,seconds,centre_hz,rate)
            SELECT md5('invented picker row '||i)::uuid,'/invented/recording/'||i,
                'EX-Distractor', '2030-01-01'::timestamptz+i*interval '1 minute',120,
                CASE WHEN i=35 THEN 80000000 END,48000 FROM generate_series(1,35) s(i)
            RETURNING uid,path
        ), sets AS (
            INSERT INTO viewer_derived.clip_set (recording,plan,ordinal,published,attempt,start,clips,state)
            SELECT uid,%s,split_part(path,'/',4)::int,true,1,'2030-01-01',0,'available' FROM newer
            RETURNING id
        ) INSERT INTO viewer_derived.spectrum
            (set_id,low_hz,high_hz,seconds,levels,bytes,index_bytes,sha256,index_sha256,state,seen)
        SELECT id,79900000,80100000,120,'[]',2000,100,'hash','index','available',1 FROM sets""",
        ("ec" * 32,),
    )
    [(missing,)] = viewer.pg.execute("SELECT md5('invented picker row 35')::uuid").fetchall()
    viewer.expected.add(f"404 for /api/v1/recordings/{missing.hex}/spectrum")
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
    _archive_picker(page, viewer, recording)


def _archive_picker(page: Page, viewer: Viewer, recording: str) -> None:
    page.goto(f"{viewer.url}#/workbench")
    table = page.get_by_role("table", name="Recording archive")
    expect(table).to_contain_text("EX-Distractor")
    saved = table.get_by_role("row").filter(has_text="EX-Archive")
    expect(saved).to_have_count(0)
    with page.expect_response(lambda r: "/recordings?" in r.url and "after=" in r.url):
        page.get_by_role("button", name="More recordings").click()
    search = page.get_by_role("searchbox", name="Search recordings")
    search.fill("EX-Archive")
    search.press("Enter")
    expect(saved).to_contain_text("Has spectrum")
    expect(saved).to_contain_text("Has clips")
    page.get_by_label("Has clips", exact=True).select_option("0")
    expect(table).to_be_hidden()
    page.get_by_label("Has clips", exact=True).select_option("1")
    page.get_by_label("Has spectrum", exact=True).select_option("1")
    with page.expect_response(lambda r: "/recordings?" in r.url and "sort=frequency" in r.url):
        page.get_by_label("Sort recordings").select_option("frequency")
    expect(saved).to_be_visible()
    _shot(page, viewer, "archive")
    saved.get_by_role("link").click()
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
