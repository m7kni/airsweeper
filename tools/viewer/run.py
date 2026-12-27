"""Run the viewer's browser checks against the real command, database and invented data.

Each file tools/viewer/check_NAME.py is one check. It needs two functions, and nothing lists it:

    def check(page, viewer):      the ordinary path. Any input is allowed
    def keyboard(page, viewer):   the same job with page.keyboard only. Any pointer use fails it

Both run at 1440 px in light and in dark, each time with a new database copy, server and browser
profile. A page error, a failed request or a request to another site fails the check.

The viewer can only read, unless the file has the line EDITS = True. Then it can also edit, and it
runs its worker and has a private folder for copies and exports.
"""

from __future__ import annotations

import argparse
import importlib
import sys
import traceback
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Literal
from urllib.parse import urlsplit

import psycopg
from playwright.sync_api import (
    Browser,
    BrowserContext,
    Locator,
    Page,
    Request,
    Response,
    sync_playwright,
)

from tests.viewer import data
from tests.viewer.data import servers

WIDTH, HEIGHT = 1440, 900
THEMES: tuple[Literal["light", "dark"], ...] = ("light", "dark")
PATHS = ("check", "keyboard")
CHANGED = "ERR_NETWORK_CHANGED"
TRIES = 5  # for a run that was cut off by CHANGED, and for no other failure
# Playwright's own click and hover send trusted pointer events. Enter on a button does not.
# The note is kept here and not in the page, because a navigation throws the page's state away.
NOTE_POINTER = """for (const type of ['pointerdown', 'pointermove', 'wheel'])
  addEventListener(type, (event) => { if (event.isTrusted) window.notePointer(type); }, true)"""


@dataclass(frozen=True)
class Viewer:
    url: str  # ends in a slash
    theme: Literal["light", "dark"]
    pg: psycopg.Connection  # this run's own database, to compare with what the page shows
    expected: set[str] = field(default_factory=set)  # errors a check asks for: "504 for /api/v1/x"
    audio: Path | None = None  # the folder of stored sound, for a check that sets SOUND = True
    copies: Path | None = None  # the folder of cleaned sound, for a check that sets COPIES = True

    def tab_to(self, page: Page, target: Locator, most: int = 100) -> None:
        """Press Tab until the target has the focus, as someone without a mouse would."""
        for _ in range(most):
            page.keyboard.press("Tab")
            if target.evaluate("node => node === document.activeElement"):
                return
        raise AssertionError(f"Tab does not reach {target}")


def names() -> list[str]:
    return sorted(p.stem.removeprefix("check_") for p in Path(__file__).parent.glob("check_*.py"))


class NetworkChanged(Exception):
    """Chromium drops every request when any container on this machine starts or stops."""


def _refuse(*_: Any, **__: Any) -> None:
    raise AssertionError("a check must use the real API, so page.route is not allowed")


def _watch(context: BrowserContext, url: str, wanted: set[str]) -> list[str]:
    """Collect what goes wrong behind the back of every page, one that the check opens included."""
    faults: list[str] = []
    home = urlsplit(url).netloc

    def visited(link: str) -> None:
        address = urlsplit(link)
        if address.scheme in ("http", "https", "ws", "wss") and address.netloc != home:
            faults.append(f"a request to another site: {address.netloc}")

    def answered(response: Response) -> None:
        fault = f"{response.status} for {urlsplit(response.url).path}"
        if response.status >= 400 and response.url not in expected and fault not in wanted:
            faults.append(fault)

    def failed(request: Request) -> None:
        if request.failure != "net::ERR_ABORTED":  # the page itself may drop a request
            faults.append(f"{request.failure} for {urlsplit(request.url).path}")

    expected: set[str] = {url + "favicon.ico"}

    def refuse_fakes(target: BrowserContext | Page) -> None:
        for name in ("route", "route_from_har", "route_web_socket"):
            setattr(target, name, _refuse)

    def opened(page: Page) -> None:
        page.on("websocket", lambda socket: visited(socket.url))
        refuse_fakes(page)

    context.on("weberror", lambda error: faults.append(f"page error: {error.error}"))
    context.on("request", lambda request: visited(request.url))
    context.on("response", answered)
    context.on("requestfailed", failed)
    context.on("page", opened)
    refuse_fakes(context)
    return faults


def _run(work: Callable, path: str, browser: Browser, viewer: Viewer, shot: Path | None) -> None:
    context = browser.new_context(
        viewport={"width": WIDTH, "height": HEIGHT}, color_scheme=viewer.theme
    )
    try:
        pointer: list[str] = []
        context.expose_function("notePointer", pointer.append)
        context.add_init_script(NOTE_POINTER)
        context.set_default_timeout(5000)
        faults = _watch(context, viewer.url, viewer.expected)
        page = context.new_page()
        try:
            work(page, viewer)
        except Exception as error:
            if any(CHANGED in fault for fault in faults):
                raise NetworkChanged from error
            for fault in faults:  # often the reason
                error.add_note(f"also: {fault}")
            raise
        finally:
            if shot:
                page.screenshot(path=shot, full_page=True)
        page.wait_for_timeout(100)  # events arrive only while Playwright waits
        if any(CHANGED in fault for fault in faults):
            raise NetworkChanged
        assert not faults, "; ".join(faults)
        assert path != "keyboard" or not pointer, f"the keyboard path used the pointer: {pointer}"
    finally:
        context.close()


def main(arguments: list[str] | None = None) -> int:
    known = names()
    parser = argparse.ArgumentParser(prog="just viewer-check", description="Run browser checks.")
    parser.add_argument("name", nargs="*", help=f"one of: {', '.join(known)}. All without a name")
    parser.add_argument("--shots", type=Path, metavar="FOLDER", help="keep a picture of each run")
    options = parser.parse_args(arguments)
    if unknown := set(options.name) - set(known):
        parser.error(f"no check called {', '.join(sorted(unknown))}; there is {', '.join(known)}")
    if options.shots:
        options.shots.mkdir(parents=True, exist_ok=True)
    modules = {n: importlib.import_module(f"tools.viewer.check_{n}") for n in options.name or known}
    for name, module in modules.items():
        if missing := [path for path in PATHS if not hasattr(module, path)]:
            parser.error(f"check_{name}.py has no function {' or '.join(missing)}")
    failed = 0
    with (
        TemporaryDirectory() as scratch,
        servers.paradedb() as (_, dsn),
        sync_playwright() as playwright,
        playwright.chromium.launch() as browser,
    ):
        folder = Path(scratch)
        with servers.connect(dsn) as pg:
            data.fill(pg, folder)
            servers.reader(pg, dsn)
        (folder / "audio").mkdir()
        for name, module in modules.items():
            audio = folder / "audio" if getattr(module, "SOUND", False) else None
            edits, cleans = (getattr(module, name, False) for name in ("EDITS", "COPIES"))
            more = ""
            if cleans:  # there is no model, so a new copy cannot be made
                more += f"cleaner = ['{sys.executable}', 'no-model']\n"
            if audio:
                more += f"[viewer.roots.audio]\nprefix = '{data.AUDIO}'\nfolder = '{audio}'\n"
            for theme in THEMES:
                for path in PATHS:
                    title = f"{name} {theme} {path}"
                    shot = options.shots and options.shots / f"{title.replace(' ', '-')}.png"
                    try:
                        for attempt in range(1, TRIES + 1):
                            try:
                                with (
                                    TemporaryDirectory(dir=folder) as private,  # has mode 700
                                    servers.copy(dsn, "one_run") as own,
                                    servers.connect(own) as pg,
                                    servers.viewer(
                                        folder,
                                        servers.as_reader(own),
                                        more,
                                        edit=own if edits else None,
                                        copies=Path(private) if edits or cleans else None,
                                    ) as url,
                                ):
                                    pg.execute("SET search_path=radio,public")
                                    viewer = Viewer(
                                        url, theme, pg, audio=audio, copies=Path(private)
                                    )
                                    _run(getattr(module, path), path, browser, viewer, shot)
                                break
                            except NetworkChanged:
                                print("again  ", title, "because this machine's network changed")
                                if attempt == TRIES:
                                    raise
                        print("passed ", title, flush=True)
                    except Exception:  # noqa: BLE001 - report every check, then fail at the end
                        failed += 1
                        print("FAILED ", title, flush=True)
                        traceback.print_exc()
    print(f"{failed} of {len(modules) * len(THEMES) * len(PATHS)} runs failed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
