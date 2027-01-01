"""The real viewer and SDK, with a disposable collector on loopback only."""

from __future__ import annotations

import json
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Thread
from typing import Any

from playwright.sync_api import Page, expect

from airsweeper import __version__
from tests.viewer.data import servers
from tools.viewer.check_player import until
from tools.viewer.check_search import prepare
from tools.viewer.run import Viewer

QUERY_CHOICES = ("EX-A markedpreview", "EX-B markedchoice")


def prepare_choices(viewer: Viewer) -> None:
    prepare(viewer)
    viewer.pg.execute("INSERT INTO viewer.tag(name) VALUES (%s), (%s)", QUERY_CHOICES)


def choose_query(tab: Page) -> None:
    box = tab.get_by_role("combobox", name="Search everything")
    for prefix, label in zip(("EX-A", "EX-B"), QUERY_CHOICES, strict=True):
        box.fill(f"tag:{prefix}")
        expect(tab.get_by_role("option", name=f'tag:"{label}"', exact=True)).to_be_visible()
    box.press("ArrowDown")
    box.press("Enter")
    tab.keyboard.insert_text(" additional words")
    expect(box).to_have_value(f'tag:"{QUERY_CHOICES[1]}" additional words')
    # A normal shell update after the choice lets the check wait for the preceding replay events.
    tab.evaluate("document.querySelector('#top').append(document.createElement('kbd'))")


def replay_events(batches: list[dict[str, Any]]) -> list[str]:
    return [
        e["attributes"]["event"]
        for b in batches
        for e in b.get("events", [])
        if e["name"] == "faro.session_recording.event"
    ]


def shell_updated(batches: list[dict[str, Any]]) -> bool:
    return any(
        add["node"].get("tagName") == "kbd"
        for event in map(json.loads, replay_events(batches))
        if event["type"] == 3 and event["data"]["source"] == 0
        for add in event["data"]["adds"]
    )


@contextmanager
def collect(batches: list[dict[str, Any]], stalled: Event | None = None):
    class Collector(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_OPTIONS(self):
            self.reply(204)

        def reply(self, status: int):
            self.send_response(status)
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Headers", "*")
            self.send_header("Access-Control-Allow-Methods", "POST")
            self.end_headers()

        def do_POST(self):
            batches.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            if stalled is not None:
                stalled.wait(timeout=20)
                self.reply(503)
            else:
                self.reply(204)

    with ThreadingHTTPServer(("127.0.0.1", 0), Collector) as server:
        thread = Thread(target=server.serve_forever)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}"
        finally:
            if stalled is not None:
                stalled.set()
            server.shutdown()
            thread.join()


def exercise(
    page: Page, viewer: Viewer, *, full: bool, trace: bool = True, record: bool = True
) -> None:
    browser = page.context.browser
    assert browser
    batches: list[dict[str, Any]] = []
    with TemporaryDirectory() as scratch, collect(batches) as collector:
        options = f"""[viewer.faro]
url = '{collector}/collect'
name = 'invented'
environment = 'test'
tracing = {str(trace).lower()}
replay = {str(record).lower()}
full_text = {str(full).lower()}
"""
        with (
            servers.viewer(Path(scratch), servers.as_reader(viewer.pg.info.dsn), options) as url,
            browser.new_context(color_scheme=viewer.theme) as context,
        ):
            tab = context.new_page()
            requests = []
            tab.on("request", requests.append)
            errors = []
            tab.on("pageerror", lambda error: errors.append(str(error)))
            response = tab.goto(url + "#/home?q=markedquery&item=markeditem")
            assert response is not None
            assert response.headers["content-security-policy"].endswith(
                f"; connect-src 'self' {collector}; media-src 'self' blob:"
            )
            until(tab, "!!window.faro?.api")
            tab.evaluate("""() => {
              const label = document.createElement('label');
              label.textContent = 'markedlabel';
              const input = document.createElement('input');
              input.type = 'password';
              input.id = 'invented';
              document.querySelector('#top').append(label, input);
              label.title = 'markedattribute';
              const content = document.createElement('p');
              content.textContent = 'markedcontent';
              document.querySelector('#view').append(content);
              const link = document.createElement('a');
              link.href = '/markedpath?private=markedquery';
              document.querySelector('#side').append(link);
              console.error('markedconsole');
              setTimeout(() => { throw Error('markedexception'); }, 0);
              return fetch('/missing/markedkey?q=markedquery').then(reply => reply.text());
            }""")
            tab.locator("#topq").fill("markedsearch")
            if record:
                choose_query(tab)
            tab.locator("#invented").fill("markedpassword")
            viewer.tab_to(tab, tab.get_by_role("link", name="Catalogue", exact=True))
            tab.keyboard.press("Enter")
            until(tab, "location.hash.startsWith('#/catalogue')")
            tab.expose_function(
                "delivered",
                lambda: complete(batches, trace, record) and (not record or shell_updated(batches)),
            )
            try:
                until(tab, "delivered()", timeout=15)
            except AssertionError as error:
                error.add_note(str(summary(batches)))
                error.add_note(
                    str(
                        [
                            e["attributes"].get("responseStatus")
                            for b in batches
                            for e in b.get("events", [])
                            if e["name"] == "faro.performance.resource"
                        ]
                    )
                )
                raise
            assert errors == ["markedexception"]
            assert any(
                m["type"] == "web-vitals" and m["values"]
                for b in batches
                for m in b.get("measurements", [])
            )
            assert any(b["traces"]["resourceSpans"] for b in batches if "traces" in b) is trace
            assert any("faro-web-tracing." in r.url for r in requests) is trace
            assert any("faro-instrumentation-replay." in r.url for r in requests) is record
            assert all(r.url.startswith((url, collector + "/")) for r in requests)
            assert all(
                "traceparent" not in r.headers for r in requests if r.url.startswith(collector)
            )
            assert (
                any("traceparent" in r.headers for r in requests if "markedkey" in r.url) is trace
            )
            assert batches[0]["meta"]["app"] == {
                "name": "invented",
                "version": __version__,
                "environment": "test",
            }
            wire = json.dumps(batches)
            assert url not in wire
            assert collector not in wire
            for marker in (
                "query",
                "item",
                "key",
                "console",
                "exception",
                "password",
                "attribute",
                "content",
                "path",
            ):
                assert "marked" + marker not in wire
            assert all(label not in wire for label in QUERY_CHOICES), (
                "query choices follow replay conventions"
            )
            replay = replay_events(batches)
            assert bool(replay) is record
            assert any(json.loads(event)["type"] == 2 for event in replay) is record
            other = json.loads(wire)
            for batch in other:
                for event in batch.get("events", []):
                    if event["name"] == "faro.session_recording.event":
                        del event["attributes"]["event"]
            without_replay = json.dumps(other)
            assert "markedsearch" not in wire and "additional words" not in wire
            assert "markedlabel" not in without_replay
            assert ("markedlabel" in wire) is full
            assert any("markedlabel" in event for event in replay) is full


def summary(batches):
    return {key for batch in batches for key in batch} | {
        e["name"] for batch in batches for e in batch.get("events", [])
    }


def complete(batches, trace, record):
    events = [event for batch in batches for event in batch.get("events", [])]
    needed = {"exceptions", "logs", "measurements", "session_start"}
    if trace:
        needed.add("traces")
    if record:
        needed.add("faro.session_recording.event")
    return (
        needed <= summary(batches)
        and any(e["attributes"].get("toView") == "catalogue" for e in events)
        and any(str(e["attributes"].get("responseStatus")) == "404" for e in events)
    )


def unavailable(page: Page, viewer: Viewer) -> None:
    """Hold a real POST open across one navigation and refuse it before the next."""
    browser = page.context.browser
    assert browser
    batches: list[dict[str, Any]] = []
    release = Event()
    with TemporaryDirectory() as scratch, collect(batches, release) as collector:
        options = f"[viewer.faro]\nurl = '{collector}/collect'\n"
        with (
            servers.viewer(Path(scratch), servers.as_reader(viewer.pg.info.dsn), options) as url,
            browser.new_context(color_scheme=viewer.theme) as context,
        ):
            tab = context.new_page()
            errors = []
            tab.on("pageerror", errors.append)
            tab.expose_function("waiting", lambda: bool(batches))
            tab.goto(url + "#/home")
            until(tab, "waiting()")
            with tab.expect_response(collector + "/collect", timeout=5000) as answer:
                tab.get_by_role("link", name="Catalogue", exact=True).click(timeout=3000)
                until(tab, "location.hash.startsWith('#/catalogue')", timeout=3)
                release.set()
            assert answer.value.status == 503
            tab.go_back()
            until(tab, "location.hash.startsWith('#/home')", timeout=3)
            assert not errors


def check(page: Page, viewer: Viewer) -> None:
    prepare_choices(viewer)
    page.goto(viewer.url)
    exercise(page, viewer, full=False)
    exercise(page, viewer, full=False, record=False)
    unavailable(page, viewer)


def keyboard(page: Page, viewer: Viewer) -> None:
    prepare_choices(viewer)
    page.goto(viewer.url)
    exercise(page, viewer, full=True)
    exercise(page, viewer, full=False, trace=False)
    viewer.tab_to(page, page.get_by_role("link", name="Catalogue", exact=True))
    page.keyboard.press("Enter")
    expect(page).to_have_url(viewer.url + "#/catalogue")
