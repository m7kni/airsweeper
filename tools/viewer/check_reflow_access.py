"""Read the compact viewer through real routes in both themes."""

from __future__ import annotations

import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, cast
from urllib.parse import urlencode

from playwright.sync_api import Locator, Page, expect

from tests.viewer.data import calls
from tests.viewer.test_edits import World
from tests.viewer.test_signal import CENTRE, Bench, Cut, digest, message
from tools.viewer.check_calls import keys, load
from tools.viewer.check_edits import activate
from tools.viewer.check_pictures import viewer_settings as picture_settings
from tools.viewer.check_player import tone, until
from tools.viewer.check_search import prepare, rows, settled, visit
from tools.viewer.check_trunked_timeline import fixture as timeline_fixture
from tools.viewer.check_trunked_timeline import mount as timeline_mount
from tools.viewer.run import Viewer

if TYPE_CHECKING:
    import psycopg

    from airsweeper.viewer.settings import Settings

EDITS = True
SOUND = True
SPACING = """() => document.querySelectorAll('*').forEach(node => {
  for (const [name, value] of [['line-height', '1.5'], ['letter-spacing', '.12em'], ['word-spacing', '.16em']]) {
    node.style.setProperty(name, value, 'important');
  }
  if (node.matches('p')) node.style.setProperty('margin-block-end', '2em', 'important');
})"""
OVERFLOW = """nodes => nodes.flatMap(node => {
  if (!node.getClientRects().length) return [];
  const { left, right } = node.getBoundingClientRect();
  return left < -1 || right > innerWidth + 1 || node.scrollWidth > node.clientWidth
    ? [[node.className || node.id || node.tagName, node.clientWidth, node.scrollWidth,
        Math.round(left), Math.round(right)]] : [];
})"""
TEXT = """nodes => nodes.flatMap(node => {
  const box = node.getBoundingClientRect();
  const text = [...node.childNodes].filter(child => child.nodeType === Node.TEXT_NODE && child.textContent.trim());
  return text.flatMap(child => {
    const range = new Range();
    range.selectNodeContents(child);
    return [...range.getClientRects()].some(r => r.top < box.top - 1 || r.bottom > box.bottom + 1 ||
        r.left < box.left - 1 || r.right > box.right + 1) ? [child.textContent] : [];
  });
})"""
AVAILABLE = """() => {
  const bars = [...document.querySelectorAll('#top, #bottom, .rbar, #player, #exports')].flatMap(n => {
    const { top, bottom, height } = n.getBoundingClientRect();
    return height && ['fixed', 'sticky'].includes(getComputedStyle(n).position)
      ? [[Math.max(0, top), Math.min(innerHeight, bottom)]] : [];
  }).filter(([a, b]) => b > a).sort(([a], [b]) => a - b);
  let end = 0, gap = 0;
  for (const [top, bottom] of bars) {
    gap = Math.max(gap, top - end);
    end = Math.max(end, bottom);
  }
  return Math.round(Math.max(gap, innerHeight - end));
}"""
HIT = """node => {
  const { left, top, width, height } = node.getBoundingClientRect();
  return node.contains(document.elementFromPoint(left + width / 2, top + height / 2));
}"""


def viewer_settings(folder: Path, pg: psycopg.Connection) -> str:
    pictures = picture_settings(folder, pg)
    dsn = pg.info.dsn
    settings = cast("Settings", SimpleNamespace(read_dsn=dsn, edit_dsn=dsn))
    world = World(pg, folder, folder / "viewer.toml", settings)
    bench = Bench(world, folder / "sets")
    bench.load(message(20, seconds=0.02), message(25, seconds=0.02), alone=True)
    bench.write([Cut(20, 0.04), Cut(25, 0.04)], info={"recording_uid": digest("recording 1")})
    with ThreadPoolExecutor(1) as pool:
        assert pool.submit(bench.read).result(90)
    return pictures + "[viewer.roots.clips]\nprefix='/invented/sets'\nfolder='sets'\n"


def resize(page: Page, height: int, width: int = 320) -> None:
    page.set_viewport_size({"width": width, "height": height})


def scroll_to(target: Locator, block: str = "center") -> None:
    target.evaluate("(node, block) => node.scrollIntoView({block, inline: 'nearest'})", block)


def double_text(nodes: Locator) -> None:
    # Change font size only, relative to each element's own authored size, not CSS pixel widths.
    nodes.evaluate_all("""nodes => {
      const sizes = nodes.map(node => parseFloat(getComputedStyle(node).fontSize));
      nodes.forEach((node, i) => node.style.fontSize = `${2 * sizes[i]}px`);
    }""")


def exercise(page: Page, viewer: Viewer, keyboard_only: bool) -> None:
    press = activate(page, viewer, keyboard_only, most=300)
    issues: list[str] = []

    def fit(ok: bool, problem: str) -> None:
        if not ok:
            issues.append(problem)

    def horizontal(name: str, inside: str) -> None:
        viewport = page.evaluate("[innerWidth, document.documentElement.scrollWidth]")
        overflow = page.locator(inside).evaluate_all(OVERFLOW)
        print(f"{name}: viewport and document {viewport}; overflows {overflow}", flush=True)
        fit(viewport[0] == viewport[1] and not overflow, f"{name}: content overflows sideways")

    def text(name: str, inside: str) -> None:
        clipped = page.locator(inside).evaluate_all(TEXT)
        fit(not clipped, f"{name}: text outside its box: {clipped}")

    def shot(name: str, *, full: bool = True) -> None:
        if not keyboard_only and (folder := os.getenv("REFLOW_SHOTS")):
            page.screenshot(path=Path(folder) / f"{name}-{viewer.theme}.png", full_page=full)

    def two_heights(name: str, inside: str) -> None:
        for height in (640, 256):
            resize(page, height)
            horizontal(f"{name} at 320x{height}", inside)
            shot(f"{name}-{height}")

    load(viewer, *calls.recordings())
    call = keys(viewer)["ex-lamp-three.mp3"]
    assert viewer.audio
    tone(viewer.audio / "ex-lamp-three.mp3", 1)
    prepare(viewer)
    resize(page, 640)
    rec = Bench.recording()
    picks = dict(
        viewer.pg.execute(
            """SELECT round(e.sample_start/r.rate),e.event_key
        FROM radio.event e JOIN radio.recording r ON r.id=e.recording_id
        WHERE r.uid=%s AND e.freq_hz=%s""",
            (rec, CENTRE),
        ).fetchall()
    )
    measure = {"key": picks[20], "recording": rec.hex}
    for name, query in (
        ("measure", measure),
        (
            "measure-pair",
            measure
            | {
                "other": picks[25],
                "second": rec.hex,
            },
        ),
    ):
        route = "measure" if name == "measure" else "compare"
        visit(page, viewer, f"#/{route}?" + urlencode(query))
        for side in "A" if route == "measure" else "AB":
            panel = page.get_by_role("region", name=f"Signal {side}")
            expect(panel.get_by_label("Start sample")).to_be_visible()
            plot = panel.locator("canvas")
            plot.wait_for(state="attached")
            fit(
                plot.evaluate("node => node.getBoundingClientRect().width > 0"),
                f"{name}: Signal {side} plot has no width",
            )
        two_heights(name, ".ms-panel, .ms-body, .ms-plot, .ms-inputs, .ms-axis")

    pictures = viewer.pg.execute("""SELECT key,recording FROM viewer_derived.picture
        WHERE version IN ('1.1','1.2') ORDER BY version""").fetchall()
    (first, recording), (second, _) = pictures
    visit(page, viewer, "#/pictures?" + urlencode({"key": first, "recording": recording.hex}))
    page.get_by_role("figure", name="Selected run").get_by_role("img").wait_for()
    two_heights("picture", ".picture-run-body, .picture-run dl, .picture-run dd")
    compare = page.get_by_role("combobox", name="Compare with")
    if keyboard_only:
        viewer.tab_to(page, compare)
        page.keyboard.press("End")
    else:
        compare.select_option(second)
    for name in ("First run", "Second run"):
        image = page.get_by_role("figure", name=name).get_by_role("img")
        image.wait_for()
        until(page, "img => img.complete && img.naturalWidth > 0", arg=image.element_handle())
    two_heights(
        "pictures", ".picture-controls, .picture-run-body, .picture-run dl, .picture-run dd"
    )
    values = page.locator(".picture-run dd").evaluate_all(
        "nodes => nodes.map(n => Math.round(n.getBoundingClientRect().width))"
    )
    print(f"Pictures fact value widths: {values}", flush=True)
    fit(bool(values) and min(values) > 0, "Pictures: some fact values have no width")

    visit(page, viewer, "#/unknown")
    press(page.get_by_text("Filter by frequency, strength or shape", exact=True))
    expect(page.get_by_role("combobox", name="Modulation")).to_be_visible()
    two_heights("unknown", ".unknown-fields, .unknown-fields label, .unknown-body .cards")
    widths = page.locator(".unknown-fields input").evaluate_all(
        "nodes => nodes.map(n => Math.round(n.getBoundingClientRect().width))"
    )
    print(f"Unknown filter widths: {widths}", flush=True)
    fit(bool(widths) and min(widths) > 57, "Unknown: a filter input is no wider than 57 px")
    page.evaluate(SPACING)
    horizontal("Unknown with text spacing", ".unknown-fields, .unknown-fields label")
    shot("unknown-spacing")

    search = "#/search?type=pocsag&check=failed"
    visit(page, viewer, search)
    settled(page)
    quick_links = page.get_by_role("navigation", name="Quick links")
    quick_links.get_by_role("link").first.wait_for()
    help_button = page.get_by_role("button", name="Keyboard shortcuts")
    press(help_button)
    dialog = page.get_by_role("dialog", name="Keyboard shortcuts")
    expect(dialog.get_by_role("checkbox")).to_be_visible()
    two_heights("shortcuts", "dialog[open], .dlg-b, .keys, .keys > div, .keys dd")
    page.evaluate(SPACING)
    double_text(dialog.locator("h2, label, label span, p, dt, dd, kbd, button"))
    horizontal("Shortcuts with larger text and spacing", "dialog[open], .keys, .keys dd")
    text("Shortcuts with larger text and spacing", ".keys dd, .keys kbd")
    shot("shortcuts-spacing", full=False)
    page.keyboard.press("Escape")
    expect(dialog).to_be_hidden()
    page.reload()
    settled(page)

    resize(page, 640)
    horizontal("Search at 320x640", ".rbar, .rbar .rline, #top, #bottom")
    resize(page, 256)
    scroll_to(rows(page).nth(5))
    available = page.evaluate(AVAILABLE)
    print(f"Search reading area at 320x256: {available} px", flush=True)
    fit(available >= 120, "Search at 320x256: less than 120 px of reading space")
    shot("search-short-reading", full=False)
    page.evaluate(SPACING)
    double_text(page.locator("#top .brand, #bottom :is(a, button), .rbar .btn"))
    horizontal("Search with larger text and spacing", "#top, #bottom, .rbar .rline, .rbar .btn")
    text("Search with larger text and spacing", "#top .brand, #bottom :is(a, button), .rbar .btn")
    shot("search-spacing")

    # Start a real export and queue invented sound without playing it.
    resize(page, 640, 375)
    visit(page, viewer, search)
    settled(page)
    press(page.get_by_role("button", name="Export 15 matches"))
    press(page.get_by_role("dialog").get_by_role("button", name="Export", exact=True))
    download = page.get_by_role("region", name="Exports").get_by_role("button", name="Download")
    expect(download).to_be_visible(timeout=20_000)
    visit(page, viewer, f"#/calls?item={call}")
    details = page.get_by_role("complementary", name="Details")
    press(details.get_by_role("button", name="Add to queue", exact=True))
    expect(page.get_by_role("region", name="Player")).to_be_visible()
    page.keyboard.press("Escape")
    expect(details).to_be_hidden()
    page.goto(viewer.url + search)
    settled(page)
    # The notice timer pauses on hover. Leave it before measuring the steady layout.
    if not keyboard_only:
        page.mouse.move(1, 1)
    expect(page.locator("#toast")).to_be_hidden(timeout=15_000)
    resize(page, 256)
    queue = page.get_by_role("region", name="Player").get_by_role("button", name="Queue: ")
    expect(queue).to_be_visible()
    scroll_to(rows(page).nth(5))
    available = page.evaluate(AVAILABLE)
    print(f"Search reading area with the player at 320x256: {available} px", flush=True)
    fit(available >= 120, "Search with the player: less than 120 px of reading space")
    player = page.get_by_role("region", name="Player")
    play = player.get_by_role("button", name="Play", exact=True)
    for control in (queue, play):
        fit(control.evaluate(HIT), "Player: a playback control is covered while reading results")
    shot("search-short-player", full=False)

    # A non-overlay scrollbar and wider glyphs can change which controls share a row.
    layout = player.evaluate("""node => {
      const before = node.style.cssText;
      node.style.scrollbarGutter = 'stable';
      node.style.letterSpacing = '.12em';
      return before;
    }""")
    for name, control in (("Queue", queue), ("Play", play)):
        box = control.bounding_box()
        visible = control.evaluate(HIT)
        print(f"Player with wider labels: {name} bounds {box}, hit={visible}", flush=True)
        fit(visible, f"Player with wider labels: {name} is covered while reading results")
        fit(
            bool(box and box["y"] >= 0 and box["y"] + box["height"] <= 256),
            f"Player with wider labels: {name} extends past the viewport",
        )
    shot("search-short-player-wide-labels", full=False)
    if keyboard_only:
        close = player.get_by_role("button", name="Clear the queue and close the player")
        viewer.tab_to(page, close, most=300)
        fit(close.evaluate(HIT), "Player: tabbing to Close leaves it behind the dock edge")
    player.evaluate("(node, before) => node.style.cssText = before", layout)
    # Put these controls in the reading area, above the player at the foot of the page.
    scroll_to(download, "start")
    fit(download.evaluate(HIT), "Exports: the download control is covered at short height")
    shot("search-short-export", full=False)
    nav = quick_links.get_by_role("link").last
    scroll_to(nav, "start")
    fit(nav.evaluate(HIT), "Quick links: navigation is covered at short height")

    # Give the short viewport a wrapped header without depending on the host's font or time zone.
    double_text(page.locator("#top .brand"))
    header = page.locator("#top")
    assert header.evaluate("""node =>
      node.querySelector('#themeb').offsetTop > node.querySelector('#menub').offsetTop + 30
    """), "Expected the header to wrap at 320px"
    until(page, "async () => { await new Promise(requestAnimationFrame); return true; }")
    scroll_to(nav, "start")
    bounds = nav.evaluate("""node => {
      const {top, height} = node.getBoundingClientRect();
      return {headerBottom: document.querySelector('#top').getBoundingClientRect().bottom,
        scrollPaddingTop: getComputedStyle(document.documentElement).scrollPaddingTop,
        linkCentre: top + height / 2, playerTop: document.querySelector('#player').getBoundingClientRect().top};
    }""")
    print(f"Quick links below a wrapped header: {bounds}", flush=True)
    fit(nav.evaluate(HIT), "Quick links: navigation is covered at short height")
    shot("search-short-quick-links", full=False)

    # These charts deliberately keep two-dimensional data, but their label boxes must grow.
    resize(page, 640, 1024)
    events = timeline_fixture(viewer)
    visit(page, viewer, "#/home?night=2025-10-25")
    expect(page.get_by_role("heading", name="Hour by hour")).to_be_visible()
    page.evaluate(SPACING)
    double_text(page.locator(".xax, .xax span"))
    text("Chart axis with larger text and spacing", ".xax span")
    axis = page.locator(".xax").first
    fit(
        axis.evaluate("axis => axis.clientHeight >= axis.scrollHeight"),
        "Chart axis: labels clip vertically",
    )
    shot("chart-spacing")
    timeline = timeline_mount(page, events)
    expect(timeline).to_be_visible()
    page.evaluate(SPACING)
    double_text(timeline.locator(".timeline-mark:not(.timeline-point)"))
    fit(
        timeline.locator(".timeline-track").evaluate_all("""tracks => tracks.every(track => {
      const bottom = track.getBoundingClientRect().bottom;
      return [...track.querySelectorAll('.timeline-mark > span:not(.sr)')]
        .every(label => label.getBoundingClientRect().bottom <= bottom &&
          label.getBoundingClientRect().bottom <= label.parentElement.getBoundingClientRect().bottom);
    })"""),
        "Timeline: a larger label exceeds its mark or lane",
    )
    shot("timeline-spacing")
    assert not issues, "Compact viewer reflow:\n" + "\n".join(issues)


def check(page: Page, viewer: Viewer) -> None:
    exercise(page, viewer, False)


def keyboard(page: Page, viewer: Viewer) -> None:
    exercise(page, viewer, True)
