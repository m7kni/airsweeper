"""Compare two readings and keep only the owner's choice as a correction."""

from __future__ import annotations

import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from typing import cast

from playwright.sync_api import Page, expect

from airsweeper.synth.paging import TEXT
from tests.viewer.data import servers
from tests.viewer.test_edits import World
from tests.viewer.test_media_catalogue import CENTRE, digest
from tests.viewer.test_redecode import Bench, generated, page_item
from tools.viewer.check_search import prepare
from tools.viewer.run import Viewer, _run


def _try(page: Page, viewer: Viewer, *, keys: bool) -> None:
    with TemporaryDirectory() as name:
        folder = Path(name)
        root = folder / "sets"
        root.mkdir()
        dsn = viewer.pg.info.dsn
        settings = SimpleNamespace(read_dsn=dsn, edit_dsn=dsn)
        world = cast(World, SimpleNamespace(pg=viewer.pg, folder=folder, settings=settings))
        bench = Bench(world, root)
        at = 30 if keys else 20
        bench.load(page_item(at), page_item(40), alone=True)
        bench.write([generated(shorter=keys)], info={"recording_uid": digest("recording 1")})
        prepare(viewer)
        with ThreadPoolExecutor(1) as other:
            assert other.submit(bench.read).result(60)
        rec = bench.recording().hex
        key = bench.keys[f"{CENTRE} {at}"]
        other_key = bench.keys[f"{CENTRE} 40"]

        def open_section(on: Page, env: Viewer, who: str) -> None:
            on.goto(f"{env.url}#/home?item={who}&rec={rec}")
            summary = on.locator("#panel summary").filter(has_text="Decode again")
            expect(summary).to_be_visible()
            if keys:
                env.tab_to(on, summary)
                on.keyboard.press("Enter")
            else:
                summary.click()

        open_section(page, viewer, other_key)
        expect(page.get_by_role("button", name="Run decoder")).to_be_disabled()

        def run(on: Page, env: Viewer) -> None:
            if not keys:
                open_section(on, env, other_key)
                expect(on.get_by_role("button", name="Run decoder")).to_be_disabled()
                expect(on.get_by_text("A spectrum shows levels", exact=False)).to_be_visible()
                on.goto("about:blank")
            open_section(on, env, key)
            launch = on.get_by_role("button", name="Run decoder")
            expect(on.get_by_label("End (ms)")).to_have_value("1250" if keys else "2000")
            if keys:
                env.tab_to(on, launch)
                on.keyboard.press("Enter")
            else:
                on.get_by_label("End (ms)").fill("1700")
                decoder = on.get_by_role("combobox", name="Decoder", exact=True)
                decoder.select_option("flex")
                launch.click()
                expect(on.get_by_role("table", name="Decode comparison")).to_contain_text(
                    "no match", timeout=20000
                )
                decoder.select_option("pocsag")
                launch.click()
            table = on.get_by_role("table", name="Decode comparison")
            expect(table).to_contain_text(TEXT, timeout=20000)
            expect(table).to_contain_text("First reading")
            expect(table).to_contain_text("1200")
            # Matching protocol names must not be flagged merely because one was a code.
            cells = (
                table.get_by_role("row")
                .filter(has=on.get_by_role("rowheader", name="type", exact=True))
                .get_by_role("cell")
            )
            expect(cells).to_have_count(2)
            assert cells.nth(0).inner_text() == cells.nth(1).inner_text()
            adopt = on.get_by_role("button", name="Adopt text as correction")
            if keys:
                env.tab_to(on, adopt)
                on.keyboard.press("Enter")
            else:
                adopt.click()
            expect(on.get_by_text("Text saved as a correction.", exact=False)).to_be_visible()
            reply = on.request.get(f"{env.url}api/v1/items/{key}?recording={rec}").json()
            assert reply["texts"][0]["text"] == "First reading"
            assert reply["corrections"][0]["corrected"] == TEXT
            table.scroll_into_view_if_needed()

        options = "[viewer.roots.clips]\nprefix='/invented/sets'\nfolder='sets'\n"
        browser = page.context.browser
        assert browser
        path = "keyboard" if keys else "check"
        shots = os.environ.get("REDECODE_SHOTS")
        shot = Path(shots) / f"comparison-{viewer.theme}-{path}.png" if shots else None
        with servers.viewer(folder, servers.as_reader(dsn), options, edit=dsn) as url:
            _run(run, path, browser, Viewer(url, viewer.theme, viewer.pg), shot)


def check(page: Page, viewer: Viewer) -> None:
    _try(page, viewer, keys=False)


def keyboard(page: Page, viewer: Viewer) -> None:
    _try(page, viewer, keys=True)
