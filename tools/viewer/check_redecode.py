"""Compare two readings and keep only the owner's choice as a correction."""

from __future__ import annotations

import os
import re
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from typing import cast

from playwright.sync_api import Locator, Page, expect

from airsweeper.synth.paging import TEXT
from tests.viewer.data import AUDIO, servers
from tests.viewer.test_edits import World
from tests.viewer.test_media_catalogue import CENTRE, digest
from tests.viewer.test_redecode import Bench, generated, page_item
from tools.viewer.check_player import paused, place, play, player, reaches, says, tone, until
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
        bench.load(
            page_item(at),
            page_item(40),
            (
                "Saved call",
                "calls",
                "nfm",
                CENTRE,
                48,
                {"status": "audio", "seconds": 10, "file": "ex-saved-call.mp3"},
            ),
            alone=True,
        )
        key = bench.keys[f"{CENTRE} {at}"]
        viewer.pg.execute(
            "INSERT INTO radio.signal_shape(event_id,symbol_rate) "
            "SELECT id,2400 FROM radio.event WHERE event_key=%s",
            (key,),
        )
        audio = folder / "audio"
        audio.mkdir()
        tone(audio / "ex-saved-call.mp3", 10)
        bench.write([generated(shorter=keys)], info={"recording_uid": digest("recording 1")})
        prepare(viewer)
        with ThreadPoolExecutor(1) as other:
            assert other.submit(bench.read).result(60)
        rec = bench.recording().hex
        other_key = bench.keys[f"{CENTRE} 40"]
        call_key = bench.keys[f"{CENTRE} 48"]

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

            def focus(control: Locator) -> None:
                if not control.evaluate("el => el === document.activeElement"):
                    env.tab_to(on, control)

            def press(control: Locator) -> None:
                if keys:
                    focus(control)
                    on.keyboard.press("Enter")
                else:
                    control.click()

            def fill(control: Locator, value: str) -> None:
                if keys:
                    focus(control)
                    on.keyboard.press("ControlOrMeta+a")
                    on.keyboard.type(value)
                else:
                    control.fill(value)

            launch = on.get_by_role("button", name="Run decoder")
            listen = on.get_by_role("button", name="New listen")
            start = on.get_by_label("Start (ms)")
            end = on.get_by_label("End (ms)")
            limit = "1250" if keys else "2000"
            expect(end).to_have_value(limit)
            posts = []
            on.on("request", lambda one: posts.append(one.url) if one.method == "POST" else None)
            fill(start, "1000")
            fill(end, "1099")
            for action in (launch, listen):
                press(action)
                assert end.evaluate("field => field === document.activeElement"), (
                    "An interval shorter than 100 ms did not focus End (ms)."
                )
            assert not posts, "Invalid inputs reached the API."
            fill(start, "0")
            fill(end, limit)

            on.evaluate("""() => document.addEventListener('playing', ({target}) => {
                if (target.closest('#panel')) window.previewPlayed = true;
            }, true)""")
            play(on, f"{call_key} {rec}")
            reaches(on, 0.2)
            press(listen)
            says(on, "Paused, because other sound is playing.")
            assert paused(on)
            before = place(on)
            expect(on.get_by_text("same clip, not the original audio", exact=False)).to_be_visible()
            until(on, "window.previewPlayed === true")
            says(on, re.compile(r"^The other sound has stopped. Resume at"))
            assert paused(on) and place(on) == before
            press(player(on).get_by_role("button", name="Resume", exact=True))
            reaches(on, before + 0.2)
            press(player(on).get_by_role("button", name="Pause", exact=True))

            if not keys:
                panel = on.locator("#panel")
                panel.locator("summary", has_text="Stored data").click()
                panel.get_by_label("Listen mode").select_option("USB")
                play(on, f"{call_key} {rec}")
                reaches(on, 0.2)
                panel.get_by_role("button", name="Listen to clip").click()
                says(on, "Paused, because other sound is playing.")
                expect(panel.get_by_text("USB preview", exact=False)).to_be_visible()
                assert paused(on)
                if folder_name := os.getenv("REDECODE_SHOTS"):
                    on.screenshot(path=Path(folder_name) / f"preview-{env.theme}.png")
                says(on, re.compile(r"^The other sound has stopped. Resume at"))
                panel.locator("summary", has_text="Stored data").click()
            if keys:
                focus(end)
                on.keyboard.press("Enter")
            else:
                end.fill("1700")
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
            expect(table.get_by_role("row", name=re.compile(r"^freq hz "))).to_contain_text(
                "150.000 MHz"
            )
            expect(table.get_by_role("row", name=re.compile(r"^symbol rate "))).to_contain_text(
                "2400 Bd"
            )
            if not keys:
                history = on.get_by_role("combobox", name="Recent readings")
                expect(history.get_by_role("option").first).to_have_text(
                    re.compile(r"\d{2}:\d{2}:\d{2} (?:GMT|BST)$")
                )
            # Matching protocol names must not be flagged merely because one was a code.
            cells = (
                table.get_by_role("row")
                .filter(has=on.get_by_role("rowheader", name="type", exact=True))
                .get_by_role("cell")
            )
            expect(cells).to_have_count(2)
            assert cells.nth(0).inner_text() == cells.nth(1).inner_text()
            adopt = on.get_by_role("button", name="Adopt text as correction")
            press(adopt)
            expect(on.get_by_role("heading", name="Your corrections")).to_be_visible()
            expect(on.locator("#panel .corrected")).to_contain_text(TEXT)
            reply = on.request.get(f"{env.url}api/v1/items/{key}?recording={rec}").json()
            assert reply["texts"][0]["text"] == "First reading"
            assert reply["corrections"][0]["corrected"] == TEXT
            expect(table).to_contain_text(TEXT)
            expect(adopt).to_have_count(0)
            table.scroll_into_view_if_needed()

        options = (
            "[viewer.roots.clips]\nprefix='/invented/sets'\nfolder='sets'\n"
            f"[viewer.roots.audio]\nprefix='{AUDIO}'\nfolder='audio'\n"
        )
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
