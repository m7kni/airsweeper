"""Browser runner isolation and pointer checks, including after navigation."""

from __future__ import annotations

import sys
import threading
from collections.abc import Callable, Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

playwright = pytest.importorskip("playwright.sync_api", reason="run just viewer-check-pointer")

PAGE = b"""<!doctype html><title>Example</title><a href="/other">Go</a>
<a href="/other" target="_blank">New</a>"""


class _Pages(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.end_headers()
        self.wfile.write(PAGE)

    def log_message(self, format: str, *args: Any) -> None:
        pass


@pytest.fixture(scope="module")
def keyboard_run() -> Iterator[Callable]:
    from tools.viewer import run

    database: Any = None  # these runs have no use for one
    with (
        ThreadingHTTPServer(("127.0.0.1", 0), _Pages) as server,
        playwright.sync_playwright() as started,
        run.launch(started.chromium) as browser,
    ):
        threading.Thread(target=server.serve_forever, daemon=True).start()
        viewer: Any = run.Viewer(f"http://127.0.0.1:{server.server_port}/", "light", database)

        def go(work: Callable) -> None:
            def path(page: Any, viewer: Any) -> None:
                page.goto(viewer.url)
                work(page)

            run._run(path, "keyboard", browser, viewer, None)

        yield go
        server.shutdown()


@pytest.mark.skipif(sys.platform != "linux", reason="Linux route notifications")
def test_browser_ignores_host_address_changes(keyboard_run: Callable) -> None:
    """A Docker bridge getting an address must not notify this browser."""

    def inspect(page: Any) -> None:
        session = page.context.browser.new_browser_cdp_session()
        processes = session.send("SystemInfo.getProcessInfo")["processInfo"]
        pids = {str(process["id"]) for process in processes}
        assert pids
        # Route netlink groups RTMGRP_IPV4_IFADDR and RTMGRP_IPV6_IFADDR.
        for row in Path("/proc/net/netlink").read_text().splitlines()[1:]:
            _, protocol, pid, groups, *_ = row.split()
            if protocol == "0" and pid in pids:
                assert not int(groups, 16) & 0x110, "Chromium watches host address changes"

    keyboard_run(inspect)


@pytest.mark.parametrize("setting", ["EDITS", "SOUND", "COPIES", "viewer_settings"])
def test_private_resources_override_a_shared_path(setting: str) -> None:
    from tools.viewer import run

    module = SimpleNamespace(EDITS=False)
    assert run._share("matches", "check", module)
    # The same check's keyboard path loads another recording, even with edits off.
    assert not run._share("matches", "keyboard", module)
    assert not run._share("new_check", "check", module)
    setattr(module, setting, True)
    assert not run._share("matches", "check", module)


def _follow(page: Any) -> None:
    page.get_by_role("link", name="Go").click()
    page.wait_for_url("**/other")


def _reload(page: Any) -> None:
    page.mouse.click(300, 300)
    page.reload()


def _hover(page: Any) -> None:
    page.get_by_role("link", name="Go").hover()


def _new_tab(page: Any) -> None:
    page.get_by_role("link", name="New").focus()
    with page.expect_popup() as opened:
        page.keyboard.press("Enter")
    opened.value.get_by_role("link", name="Go").click()
    opened.value.wait_for_url("**/other")


@pytest.mark.parametrize("work", [_follow, _reload, _hover, _new_tab])
def test_pointer_use_is_remembered(keyboard_run: Callable, work: Callable) -> None:
    with pytest.raises(AssertionError, match="used the pointer"):
        keyboard_run(work)


def test_keys_alone_pass(keyboard_run: Callable) -> None:
    def work(page: Any) -> None:
        page.keyboard.press("Tab")
        page.keyboard.press("Enter")
        page.wait_for_url("**/other")

    keyboard_run(work)
