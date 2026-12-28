"""Read signal strength and the live plot through the viewer's accessibility semantics."""

from __future__ import annotations

import os
import re
from datetime import UTC, datetime
from pathlib import Path

from playwright.sync_api import Page

from tests.viewer.data import Recording
from tools.viewer import check_live
from tools.viewer.check_calls import load
from tools.viewer.check_player import until
from tools.viewer.check_search import prepare, visit
from tools.viewer.run import Viewer

FREQUENCY = 452_125_000
STRONG = "EX-Strength"
UNKNOWN = "EX-No-Strength"
STRENGTH = "18.5 dB above the noise"
PLOT = "Live spectrum and waterfall"
viewer_settings = check_live.viewer_settings


def exercise(page: Page, viewer: Viewer, *, narrow: bool) -> None:
    made = Recording("strength", "EX-Receiver-1", datetime(2025, 10, 26, 4, tzinfo=UTC), FREQUENCY)
    made.add("calls", "dmr", 30, source=STRONG, seconds=4, status="ok", snr_db=18.5)
    made.add("calls", "dmr", 45, source=UNKNOWN, seconds=4, status="ok")
    load(viewer, made)
    prepare(viewer)
    if narrow:
        page.set_viewport_size({"width": 390, "height": 900})
    layout = "narrow" if narrow else "desktop"
    gaps = []

    def capture(screen: str) -> None:
        if folder := os.environ.get("ROWTEXT_SHOTS"):
            page.screenshot(path=Path(folder) / f"{screen}-{viewer.theme}-{layout}.png")

    with check_live.service() as peer:
        for screen, address in (("search", "search?"), ("calls", "calls?tab=calls&")):
            visit(page, viewer, f"#/{address}freq={FREQUENCY}")
            until(page, "document.querySelectorAll('#view .row-main').length === 2")
            strong = page.get_by_role("button", name=re.compile(rf"^{STRONG}\b"))
            unknown = page.get_by_role("button", name=re.compile(rf"^{UNKNOWN}\b"))
            assert strong.count() == unknown.count() == 1, f"{screen}: both call rows must be named"
            if strong.and_(page.get_by_role("button", name=STRENGTH)).count() != 1:
                gaps.append(f"{screen}: row button name omits {STRENGTH}")
            assert strong.locator(".str").is_visible() != narrow, "strength bar visibility changed"
            assert unknown.locator(".str").count() == 0, "a call without strength has a bar"
            assert not unknown.and_(page.get_by_role("button", name="dB above the noise")).count()
            if narrow:
                viewer.tab_to(page, strong)
            capture(screen)

        peer.a.update(state="listening", hz=100_125_000, mode="nfm")
        visit(page, viewer, "#/live")
        until(page, "document.querySelector('#view canvas')?.getBoundingClientRect().width > 0")
        plot = page.locator("#view canvas").and_(page.get_by_role("img", name=PLOT, exact=True))
        if plot.count() != 1:
            gaps.append(f"live: canvas is not an image named {PLOT}")
        capture("live")
    assert not gaps, "; ".join(gaps)


def check(page: Page, viewer: Viewer) -> None:
    exercise(page, viewer, narrow=False)


def keyboard(page: Page, viewer: Viewer) -> None:
    exercise(page, viewer, narrow=True)
