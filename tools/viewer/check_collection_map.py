"""Open exact saved reports on the local Map, without broadening or editing a collection."""

import re
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

from playwright.sync_api import Page, expect
from psycopg.types.json import Jsonb

from tests.viewer.data import positions as made
from tools.viewer.check_edits import activate
from tools.viewer.check_search import prepare, visit
from tools.viewer.run import Viewer


def exercise(page: Page, viewer: Viewer, *, keys: bool) -> None:
    with TemporaryDirectory() as folder:
        made.load(viewer.pg, Path(folder))
    prepare(viewer)
    rows = viewer.pg.execute(
        """SELECT extract(epoch FROM e.t-r.start)::int,e.event_key,r.uid
        FROM radio.event e JOIN radio.recording r ON r.id=e.recording_id
        WHERE r.radio=%s AND e.t>=%s AND e.t<%s ORDER BY e.t""",
        (made.RECEIVER, "2025-01-03T00:00:00Z", made.END),
    ).fetchall()
    at = {
        second: {"key": key, "recording": uid.hex, "evidence": "Bench note", "verified": None}
        for second, key, uid in rows
    }
    first = {**at[10], "verified": True}
    text = at[60]  # A checked message with a position, not a position-only item.
    other = at[20]
    stale = {**other, "recording": uuid4().hex}

    def book(name: str, items: list[dict]) -> str:
        key = str(uuid4())
        viewer.pg.execute(
            "INSERT INTO viewer.edit(kind,subject,value,source) VALUES('collection',%s,%s,'hand')",
            (key, Jsonb({"name": name, "items": items, "revision": str(uuid4())})),
        )
        return key

    items = [first, stale, text, at[63], *[at[i] for i in range(70, 76)]]
    # Three records in the exclusion set still have a checked, stored position but are
    # marked protected in distinct ways. The rest include encrypted call and failed checks.
    primary = book("First bench", items)
    secondary = book("Second bench", [other])
    empty = book("Empty bench", [])
    press = activate(page, viewer, keys)
    opener = page.get_by_role("link", name="View on Map", exact=True)
    grid = page.get_by_role("region", name=re.compile("^Position grid"))
    dots = grid.get_by_role("button", name=re.compile("^Open point:"))
    table = page.get_by_role("table", name="Position reports")
    nav = page.get_by_role("navigation", name="Position view")
    api = f"{viewer.url}api/v1/collections/"
    routes = []
    page.on("request", lambda request: routes.append(urlsplit(request.url)))

    def collection(key: str, name: str) -> None:
        visit(page, viewer, f"#/collections?id={key}")
        expect(page.get_by_role("heading", name=name)).to_be_visible()

    def on_map(key: str, pattern: str = "") -> None:
        assert parse_qs(urlsplit(page.url).fragment.partition("?")[2]) == (
            {"collection": [key], "view": [pattern]} if pattern else {"collection": [key]}
        )
        expect(page.get_by_role("link", name="Open in Search")).to_have_count(0)
        expect(page.get_by_role("button", name="Draw box")).to_have_count(0)

    collection(primary, "First bench")
    assert opener.count() == 1, "Collection has no View on Map action"
    expect(page.get_by_role("button", name="Rename")).to_have_count(0)
    expect(page.get_by_text("Item no longer available", exact=True)).to_be_visible()
    press(opener)
    expect(dots).to_have_count(2)
    on_map(primary)
    press(nav.get_by_role("link", name="List", exact=True))
    expect(table.locator("tbody tr")).to_have_count(2)

    # The list's two details must be the saved receptions, not similar reports or catalogue links.
    for index, wanted in enumerate((text, first)):
        with page.expect_response(
            lambda reply, key=wanted["key"]: (
                reply.ok and urlsplit(reply.url).path.endswith("/items/" + key)
            )
        ) as detail:
            press(table.locator("tbody tr").nth(index).get_by_role("button"))
        assert detail.value.json()["recording"] == wanted["recording"]
        press(page.get_by_role("button", name="Close details"))
    assert page.request.get(api + primary).json()["items"] == items
    press(page.get_by_role("link", name="Back to collection"))
    press(page.get_by_role("link", name=re.compile(r"^Verified \(")))
    press(opener)
    expect(dots).to_have_count(1)
    on_map(primary, "verified")

    collection(secondary, "Second bench")
    press(opener)
    expect(dots).to_have_count(1)
    on_map(secondary)
    with page.expect_response(
        lambda reply: reply.ok and urlsplit(reply.url).path.endswith("/items/" + other["key"])
    ):
        press(dots)

    collection(empty, "Empty bench")
    press(opener)
    expect(
        page.get_by_role("heading", name="No checked positions in this collection view")
    ).to_be_visible()
    on_map(empty)
    missing = str(uuid4())
    viewer.expected.add(f"404 for /api/v1/collections/{missing}/positions")
    visit(page, viewer, f"#/map?collection={missing}")
    expect(page.get_by_text("This collection is no longer here.", exact=True)).to_be_visible()
    expect(grid).to_have_count(0)
    assert not any(route.path == "/api/v1/positions" for route in routes)
    for route in routes:
        if route.path.endswith("/positions"):
            assert not (parse_qs(route.query).keys() - {"view"}), route.path
            assert route.path.rsplit("/", 2)[1] in {primary, secondary, empty, missing}


def check(page: Page, viewer: Viewer) -> None:
    exercise(page, viewer, keys=False)


def keyboard(page: Page, viewer: Viewer) -> None:
    exercise(page, viewer, keys=True)
