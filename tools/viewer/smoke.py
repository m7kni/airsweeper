"""Open every viewer screen once against the same read-only invented evening."""

from pathlib import Path
from tempfile import TemporaryDirectory

from playwright.sync_api import Page, Request, Response, expect, sync_playwright

from tests.viewer import data
from tests.viewer.data import servers
from tools.viewer.check_frame import MENU
from tools.viewer.check_search import prepare, visit
from tools.viewer.run import Viewer, _watch, launch


class Requests:
    """Watch failed requests across the smoke check's fresh-page visits."""

    def __init__(self, page: Page, viewer: Viewer, faults: list[str]) -> None:
        self.page = page
        self.viewer = viewer
        self.faults = faults
        self.stream: Request | None = None
        self.retiring: Request | None = None
        page.on("response", self._response)
        page.on("requestfailed", self._failed)

    def _response(self, response: Response) -> None:
        if (
            response.request.resource_type == "eventsource"
            and response.url == self.viewer.url + "api/v1/events"
            and response.status == 200
            and response.headers.get("content-type", "").split(";")[0] == "text/event-stream"
        ):
            self.stream = response.request

    def _failed(self, request: Request) -> None:
        if request is self.retiring and request.failure == "net::ERR_ABORTED":
            self.retiring = None
            return
        self.faults.append(f"Failed request: {request.url}")

    def open(self, address: str) -> None:
        # Only the departing document's successful stream may be cancelled.
        # A failed handshake or a lost connection on the new page still counts.
        self.retiring, self.stream = self.stream, None
        visit(self.page, self.viewer, address)


def screens(page: Page, viewer: Viewer) -> None:
    """Exercise real routes, including the detail screens outside the main menu."""
    faults = _watch(page.context, viewer.url, set())
    page.on("console", lambda msg: faults.append(msg.text) if msg.type == "error" else None)
    requests = Requests(page, viewer, faults)
    # Exercise the menu and secondary routes even if a module was deleted.
    routes = {p.stem for p in Path("src/airsweeper/viewer/static/screens").glob("*.js")}
    routes.update(
        {
            "compare",
            "coverage",
            "day",
            "devices",
            "following",
            "identity",
            "measure",
            "packets",
            "rules",
            "unusual",
        }
    )
    for name in sorted(routes):
        requests.open(f"#/{name}")
        heading = page.locator("#view h1")
        expect(heading).to_be_visible()
        page.wait_for_load_state("networkidle", timeout=15000)
        expect(page.locator('#view .skel, #view [aria-busy="true"]')).to_have_count(0)
        expect(page.locator("#view .state.error, #top [role=alert]")).to_have_count(0)
        expect(page.locator("#view")).not_to_contain_text("Not built yet.")
        assert heading.inner_text().strip() not in {"", "Not found"}, name
        assert not faults, f"{name}: {faults}"
        print(f"Rendered {name}", flush=True)
    links = page.get_by_role("navigation", name="Main").get_by_role("link")
    expect(links).to_have_text(MENU)
    menu = set(links.evaluate_all("links => links.map(a => a.hash.slice(2).split('?')[0])"))
    assert not menu - routes, f"Missing screen modules: {menu - routes}"
    assert not faults, faults


def main() -> None:
    """Start the viewer with its normal database, API and Chromium fixtures."""
    with (
        TemporaryDirectory() as scratch,
        servers.paradedb() as (_, dsn),
        servers.connect(dsn) as pg,
        sync_playwright() as api,
        launch(api.chromium) as browser,
        browser.new_context() as context,
    ):
        folder = Path(scratch)
        data.fill(pg, folder)
        reader = servers.reader(pg, dsn)
        with servers.viewer(folder, reader) as url:
            viewer = Viewer(url, "light", pg)
            prepare(viewer)
            screens(context.new_page(), viewer)


if __name__ == "__main__":
    main()
