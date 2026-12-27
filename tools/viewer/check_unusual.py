"""Trace selected and earlier evenings to Search on a real synthetic database."""

from urllib.parse import urlsplit

from playwright.sync_api import Page, expect

from tests.viewer.data.unusual import weeks
from tools.viewer.check_calls import load
from tools.viewer.check_search import prepare, settled, visit
from tools.viewer.run import Viewer


def begin(page: Page, viewer: Viewer) -> None:
    load(viewer, *weeks())
    prepare(viewer)
    visit(page, viewer, "#/unusual?date=2026-04-11")
    expect(page.get_by_role("table", name="New identities")).to_contain_text("EX-3")


def check(page: Page, viewer: Viewer) -> None:
    begin(page, viewer)
    page.get_by_label("Evening", exact=True).fill("2026-03-21")
    page.get_by_role("button", name="Compare", exact=True).click()
    expect(
        page.get_by_role("status").filter(has_text="not enough matching coverage")
    ).to_be_visible()
    expect(page.get_by_role("table")).to_have_count(0)
    page.go_back()
    expect(page.get_by_label("Evening", exact=True)).to_have_value("2026-04-11")
    for title in ("Busier channels", "Busier identities"):
        table = page.get_by_role("table", name=title)
        first = table.get_by_role("row").nth(1)
        expect(first).to_contain_text("+3")
        for i, day in enumerate(
            ("2026-04-11", "2026-04-04", "2026-03-28", "2026-03-21", "2026-03-14")
        ):
            anchor = first.get_by_role("link", name=day)
            with page.expect_response(
                lambda r: urlsplit(r.url).path == "/api/v1/search"
            ) as response:
                anchor.click()
            settled(page)
            data = response.value.json()
            filters = data["filter"]
            if title == "Busier identities":
                assert filters["identities"] == [{"id": "dmr-radio::EX-1"}]
            else:
                assert filters["frequencies"] == [{"hz": 150000000, "tolerance": 0}]
            assert filters["from"].startswith(day + ("T17:" if i < 2 else "T18:"))
            assert len(data["items"]) == (1 if i else 8)
            assert {r["recording"] for r in data["items"]} == {weeks()[i].source["uid"][:32]}
            page.go_back()
            expect(anchor).to_be_visible()
    page.keyboard.press("Home")
    expect(page.get_by_role("heading", level=1)).to_be_in_viewport(ratio=1)


def keyboard(page: Page, viewer: Viewer) -> None:
    begin(page, viewer)
    anchor = page.get_by_role("table", name="New identities").get_by_role("link", name="2026-04-11")
    viewer.tab_to(page, anchor)
    page.keyboard.press("Enter")
    settled(page)
    expect(page.locator("#view .rows [data-key]")).to_have_count(6)
    page.go_back()
    expect(anchor).to_be_focused()
    page.keyboard.press("Home")
    expect(page.get_by_role("heading", level=1)).to_be_in_viewport(ratio=1)
