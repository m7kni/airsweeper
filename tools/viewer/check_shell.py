"""Changing data sets, sharing preferences between tabs and recovering missing sections."""

from urllib.parse import parse_qs, urlencode, urlsplit

from playwright.sync_api import Page, expect

from tests.viewer.data import devices
from tools.viewer.audit import axe_source
from tools.viewer.check_search import held, prepare, rows
from tools.viewer.run import Viewer, _audit


def check(page: Page, viewer: Viewer) -> None:
    prepare(viewer)
    bounds = {"from": "2025-10-25T13:00:00Z", "to": "2025-10-26T13:00:00Z"}
    tabs = page.get_by_role("navigation", name="Kind of data")
    carried = {}
    for screen, filters, current, name in [
        ("devices", {"tab": "meters", "after": devices.METER}, "Meters", "Sensors"),
        ("devices", {"tab": "sensors", "device": devices.SPARSE}, "Sensors", "Packets"),
        ("packets", {"address": "EX01"}, "Packets", "Messages"),
    ]:
        page.goto("about:blank")
        page.goto(viewer.url + f"#/{screen}?" + urlencode(bounds | filters))
        expect(tabs.locator("[aria-current=page]")).to_have_text(current)
        tabs.get_by_role("link", name=name).click()
        expect(tabs.locator("[aria-current=page]")).to_have_text(name)
        carried[name] = parse_qs(urlsplit(page.url).fragment.partition("?")[2])

    # A choice in one tab must survive an unrelated change and reload in the other.
    other = page.context.new_page()
    other.goto(viewer.url + "#/search")
    expect(other.locator("#view h1")).to_be_visible()
    other.locator("#themeb").click()
    page.locator("#zone").select_option("UTC")
    other.reload()
    theme = "dark" if viewer.theme == "light" else "light"
    expected = {key: [value] for key, value in bounds.items()}
    actual = (carried, other.locator("html").get_attribute("data-theme"))
    assert actual == (
        {"Sensors": expected | {"tab": ["sensors"]}, "Packets": expected, "Messages": expected},
        theme,
    ), actual
    expect(page.locator("html")).to_have_attribute("data-theme", theme)
    results = page.locator(".message-list .results")
    expect(results).not_to_have_attribute("aria-busy", "true")
    # Keep the real query in flight so the audit also sees the loading state.
    with held(viewer):
        other.locator("#zone").select_option("Europe/London")
        expect(page.locator("#zone")).to_have_value("Europe/London")
        expect(results).to_have_attribute("aria-busy", "true")
        expect(results.get_by_role("columnheader").first).to_be_visible()
        expect(results.get_by_role("status").filter(has_text="Loading")).to_be_visible()
        if source := axe_source.get():
            _audit(page, source)
        expect(results).to_have_attribute("aria-busy", "true")
    expect(results).not_to_have_attribute("aria-busy", "true")
    expect(results.get_by_role("columnheader").first).to_be_visible()


def keyboard(page: Page, viewer: Viewer) -> None:
    prepare(viewer)
    # Drop just the response for a static module on the first load. All API requests go through.
    session = page.context.new_cdp_session(page)
    pattern = {"urlPattern": viewer.url + "panel/source.js", "requestStage": "Response"}
    session.on(
        "Fetch.requestPaused",
        lambda request: session.send(
            "Fetch.failRequest", {"requestId": request["requestId"], "errorReason": "Aborted"}
        ),
    )
    session.send("Fetch.enable", {"patterns": [pattern]})
    page.goto(viewer.url + "#/search")
    rows(page).first.press("Enter")
    source = page.locator("#panel").get_by_text("Source", exact=True)
    expect(page.locator("#panel h2")).to_be_visible()
    session.detach()
    expect(source).to_have_count(0)
    retry = page.get_by_role("alert").get_by_role("button", name="Reload")
    retry.press("Enter")
    expect(source).to_be_visible()
    expect(retry).to_have_count(0)
