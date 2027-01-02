"""Run the viewer's browser checks against the real command, database and invented data.

Each file tools/viewer/check_NAME.py is one check. It needs two functions, and nothing lists it:

    def check(page, viewer):      the ordinary path. Any input is allowed
    def keyboard(page, viewer):   the same job with page.keyboard only. Any pointer use fails it

Both run at 1440 px in light and in dark, each time with a new browser profile. Only paths in
READ_ONLY share a prepared database and server. A page error, a failed request or a request to
another site fails the check.

The viewer can only read, unless the file has the line EDITS = True. Then it can also edit, and it
runs its worker and has a private folder for copies and exports.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib
import os
import subprocess
import sys
import traceback
from collections.abc import Callable, Generator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter
from typing import Any, Literal
from urllib.parse import urlsplit

import psycopg
from playwright.sync_api import (
    Browser,
    BrowserContext,
    BrowserType,
    Locator,
    Page,
    Request,
    Response,
    sync_playwright,
)

from tests.shares import report_cost
from tests.viewer import data
from tests.viewer.data import servers
from tools.viewer.audit import axe_source

WIDTH, HEIGHT = 1440, 900
THEMES: tuple[Literal["light", "dark"], ...] = ("light", "dark")
PATHS = ("check", "keyboard")
# EDITS controls the server, not the check. Even a read-only viewer may have a check that
# loads recordings, holds locks or changes the schema. Only these paths just read after prepare().
READ_ONLY = {
    ("frame", "check"),
    ("frame", "keyboard"),
    ("identity", "keyboard"),
    ("matches", "check"),
    ("messages", "keyboard"),
    ("results", "keyboard"),
    ("search", "keyboard"),
    ("shell", "keyboard"),
    ("shortcuts", "check"),
    ("shortcuts", "keyboard"),
}
# Playwright's own click and hover send trusted pointer events. Enter on a button does not.
# The note is kept here and not in the page, because a navigation throws the page's state away.
NOTE_POINTER = """for (const type of ['pointerdown', 'pointermove', 'wheel'])
  addEventListener(type, (event) => { if (event.isTrusted) window.notePointer(type); }, true)"""


_FOCUSABLE = (
    'a[href], button:not(:disabled), input:not(:disabled):not([type="hidden"]), '
    "select:not(:disabled), textarea:not(:disabled), summary, "
    '[tabindex]:not([tabindex="-1"]), audio[controls], video[controls]'
)
_TAB_HEADROOM = 50
_MAX_TAB_LIMIT = 1200


@dataclass(frozen=True)
class Viewer:
    url: str  # ends in a slash
    theme: Literal["light", "dark"]
    pg: psycopg.Connection  # a fresh connection, read-only for a shared snapshot
    expected: set[str] = field(default_factory=set)  # errors a check asks for: "504 for /api/v1/x"
    audio: Path | None = None  # the folder of stored sound, for a check that sets SOUND = True
    copies: Path | None = None  # the folder of cleaned sound, for a check that sets COPIES = True
    prepared: bool = False

    def tab_to(self, page: Page, target: Locator, most: int = 250) -> None:
        """Press Tab until the target has the focus, as someone without a mouse would."""
        focusable = page.evaluate(
            """selector => {
                let count = 0;
                for (const el of document.querySelectorAll(selector)) {
                    if (el.closest('[hidden], [inert]') || el.getClientRects().length === 0) continue;
                    const style = getComputedStyle(el);
                    if (style.visibility === 'hidden' || style.display === 'none') continue;
                    count += el.matches('audio[controls], video[controls]') ? 4 : 1;
                }
                return count;
            }""",
            _FOCUSABLE,
        )
        limit = max(most, min(int(focusable) + _TAB_HEADROOM, _MAX_TAB_LIMIT))
        for _ in range(limit):
            page.keyboard.press("Tab")
            if target.evaluate("node => node === document.activeElement"):
                return
        raise AssertionError(f"Tab does not reach {target}")


def _settings(module: Any, folder: Path, pg: psycopg.Connection, resources: ExitStack) -> str:
    """A check may prepare its own database and local media before the viewer starts."""
    if prepare := getattr(module, "viewer_settings", None):
        settings = prepare(folder, pg)
        return settings if isinstance(settings, str) else resources.enter_context(settings)
    return ""


def names() -> list[str]:
    return sorted(p.stem.removeprefix("check_") for p in Path(__file__).parent.glob("check_*.py"))


@contextmanager
def launch(engine: BrowserType, *, args: list[str] | None = None) -> Generator[Browser]:
    """Keep Linux bridge notifications out of this browser, not the server or test process."""
    with TemporaryDirectory() as scratch:
        env: dict[str, str | float] = dict(os.environ)
        if sys.platform == "linux" and engine.name == "chromium":
            library = Path(scratch) / "loopback.so"
            if any(c in str(library) for c in " :"):
                raise ValueError("LD_PRELOAD needs a temporary path without spaces or colons")
            source = Path(__file__).with_name("loopback.c")
            subprocess.run(
                ["cc", "-shared", "-fPIC", source, "-o", library, "-ldl"], check=True, timeout=30
            )
            env["LD_PRELOAD"] = f"{library} {env.get('LD_PRELOAD', '')}".rstrip()
        with engine.launch(env=env, args=args) as browser:
            yield browser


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

    # AbortController.abort() and navigation cancel pending requests in the page.
    cancelled = {
        "chromium": "net::ERR_ABORTED",
        "firefox": "NS_BINDING_ABORTED",
        "webkit": "Load request cancelled",
    }
    assert context.browser is not None
    abort = cancelled[context.browser.browser_type.name]

    def failed(request: Request) -> None:
        if request.failure != abort:
            faults.append(f"{request.failure} for {urlsplit(request.url).path}")

    expected: set[str] = {url + "favicon.ico"}

    def refuse_fakes(target: BrowserContext | Page) -> None:
        for name in ("route", "route_from_har", "route_web_socket"):
            setattr(target, name, _refuse)

    def opened(page: Page) -> None:
        page.on("websocket", lambda socket: visited(socket.url))
        refuse_fakes(page)

    context.on(
        "console",
        lambda msg: (
            faults.append(msg.text) if msg.text.startswith("Missing readable name:") else None
        ),
    )
    context.on("weberror", lambda error: faults.append(f"page error: {error.error}"))
    context.on("request", lambda request: visited(request.url))
    context.on("response", answered)
    context.on("requestfailed", failed)
    context.on("page", opened)
    refuse_fakes(context)
    return faults


def _axe_source(path: str) -> str:
    """Use the unmodified axe-core npm asset, without a network request in the browser."""
    try:
        source = Path(path).read_bytes()
    except OSError as error:
        raise argparse.ArgumentTypeError(str(error)) from error
    digest = "29348999450cdf2849a8e70b7912fc2da85a849da39c0d0d5394f51d4a9ed95c"
    if hashlib.sha256(source).hexdigest() != digest:
        raise argparse.ArgumentTypeError("expected axe.min.js from axe-core@4.14.1")
    return source.decode()


def _audit(page: Page, source: str) -> None:
    page.locator("main").wait_for()
    page.evaluate(source)
    violations = page.evaluate("""async () => {
        const result = await axe.run(document, {runOnly: {type: 'tag',
            values: ['wcag2a', 'wcag2aa', 'wcag21a', 'wcag21aa', 'wcag22aa']}});
        return result.violations.flatMap(rule => rule.nodes.map(node =>
            `${rule.id} at ${node.target.join(' ')}: ${node.failureSummary}`));
    }""")
    assert not violations, "axe-core violations:\n" + "\n".join(violations)


def _run(
    work: Callable,
    path: str,
    browser: Browser,
    viewer: Viewer,
    shot: Path | None,
    *,
    axe: str | None = None,
) -> None:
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
            # A check may run another browser profile against a differently configured viewer.
            source = axe if axe is not None else axe_source.get()
            with axe_source.set(source):
                work(page, viewer)
            if source:
                _audit(page, source)
        except Exception as error:
            for fault in faults:  # often the reason
                error.add_note(f"also: {fault}")
            raise
        finally:
            if shot:
                page.screenshot(path=shot, full_page=True)
        page.wait_for_timeout(100)  # events arrive only while Playwright waits
        assert not faults, "; ".join(faults)
        assert path != "keyboard" or not pointer, f"the keyboard path used the pointer: {pointer}"
    finally:
        context.close()


def _share(name: str, path: str, module: Any) -> bool:
    return (name, path) in READ_ONLY and not any(
        getattr(module, key, False) for key in ("EDITS", "COPIES", "SOUND", "viewer_settings")
    )


@contextmanager
def _snapshot(dsn: str) -> Generator[tuple[str, str, Path]]:
    from tools.viewer.check_search import prepare

    # Never serve the template: copying it for an isolated run disconnects its clients.
    with TemporaryDirectory() as scratch, servers.copy(dsn, "snapshot") as own:
        folder = Path(scratch)
        reader = servers.as_reader(own)
        with servers.viewer(folder, reader) as url:
            with servers.connect(own) as pg:
                pg.execute("SET search_path=radio,public")
                prepare(Viewer(url, "light", pg))
            yield url, reader, folder / "viewer.log"


@contextmanager
def _isolated(dsn: str, module: Any, theme: Literal["light", "dark"]) -> Generator[Viewer]:
    with (
        TemporaryDirectory() as scratch,
        servers.copy(dsn, "one_run") as own,
        servers.connect(own) as pg,
        ExitStack() as resources,
    ):
        folder = Path(scratch)
        private = folder / "copies"
        private.mkdir(mode=0o700)
        audio = folder / "audio" if getattr(module, "SOUND", False) else None
        sound = ""
        if audio:
            audio.mkdir()
            sound = f"[viewer.roots.audio]\nprefix = '{data.AUDIO}'\nfolder = '{audio}'\n"
        edits, cleans = (getattr(module, key, False) for key in ("EDITS", "COPIES"))
        # There is no model, so a new copy cannot be made.
        cleaner = f"cleaner = ['{sys.executable}', 'no-model']\n" if cleans else ""
        pg.execute("SET search_path=radio,public")
        with servers.viewer(
            folder,
            servers.as_reader(own),
            cleaner + _settings(module, folder, pg, resources) + sound,  # keys before tables
            edit=own if edits else None,
            copies=private if edits or cleans else None,
        ) as url:
            yield Viewer(url, theme, pg, audio=audio, copies=private)


@dataclass
class _Timer:
    seconds: float = 0.0

    @contextmanager
    def measure(self) -> Generator[None]:
        start = perf_counter()
        try:
            yield
        finally:
            self.seconds += perf_counter() - start


def main(arguments: list[str] | None = None) -> int:
    known = names()
    parser = argparse.ArgumentParser(prog="just viewer-check", description="Run browser checks.")
    parser.add_argument("name", nargs="*", help=f"one of: {', '.join(known)}. All without a name")
    parser.add_argument("--shots", type=Path, metavar="FOLDER", help="keep a picture of each run")
    parser.add_argument("--browser", choices=("chromium", "firefox", "webkit"), default="chromium")
    parser.add_argument(
        "--axe",
        type=_axe_source,
        metavar="FILE",
        help="audit each final page for WCAG A and AA with local axe-core@4.14.1/axe.min.js",
    )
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
    setup = _Timer()
    teardown = _Timer()
    checks = 0.0
    first_module = None
    started = perf_counter()
    with (
        TemporaryDirectory() as scratch,
        servers.paradedb() as (_, dsn),
        sync_playwright() as playwright,
        launch(getattr(playwright, options.browser)) as browser,
        ExitStack() as shard,
    ):
        print(
            f"{options.browser} {browser.version}" + (", axe-core 4.14.1" if options.axe else ""),
            flush=True,
        )
        folder = Path(scratch)
        with servers.connect(dsn) as pg:
            data.fill(pg, folder)
            servers.reader(pg, dsn)
        snapshot = None
        for name, module in modules.items():
            attempts = _Timer()
            previous_setup = setup.seconds
            for theme in THEMES:
                for path in PATHS:
                    title = f"{name} {theme} {path}"
                    shot = options.shots and options.shots / f"{title.replace(' ', '-')}.png"
                    try:
                        with attempts.measure(), ExitStack() as resources:
                            if _share(name, path, module):
                                if snapshot is None:
                                    with setup.measure():
                                        snapshot = shard.enter_context(_snapshot(dsn))
                                url, reader, _ = snapshot
                                pg = resources.enter_context(servers.connect(reader))
                                pg.execute("SET search_path=radio,public")
                                viewer = Viewer(url, theme, pg, prepared=True)
                            else:
                                viewer = resources.enter_context(_isolated(dsn, module, theme))
                            _run(
                                getattr(module, path), path, browser, viewer, shot, axe=options.axe
                            )
                        print("passed ", title, flush=True)
                    except Exception as error:  # noqa: BLE001 - report every check, then fail at the end
                        failed += 1
                        print("FAILED ", title, flush=True)
                        if (
                            snapshot is not None
                            and _share(name, path, module)
                            and (note := servers._tail(snapshot[2]))
                        ):
                            error.add_note(note)
                        traceback.print_exc()
            # The first shared check opens the snapshot for the entire shard.
            # Its scheduling weight should not depend on which check went first.
            total = attempts.seconds - (setup.seconds - previous_setup)
            checks += total
            path_name = f"tools/viewer/check_{name}.py"
            first_module = first_module or path_name
            report_cost(module=path_name, raw_s=attempts.seconds, total_s=total)
        if snapshot is not None:
            with teardown.measure():
                shard.close()
    elapsed = perf_counter() - started
    # Overhead includes both snapshot phases and the outer setup and cleanup.
    report_cost(
        # Paired browser shares write to the same job log.
        first_module=first_module,
        elapsed_s=elapsed,
        overhead_s=elapsed - checks,
        snapshot_setup_s=setup.seconds,
        snapshot_teardown_s=teardown.seconds,
    )
    print(f"{failed} of {len(modules) * len(THEMES) * len(PATHS)} runs failed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
