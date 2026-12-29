"""Group two invented radios without equating their numbers or contact directions."""

from playwright.sync_api import Locator, Page, expect

from tools.viewer.check_identity import RADIO, prepare
from tools.viewer.check_search import visit
from tools.viewer.run import Viewer

EDITS = True


def group(page: Page, viewer: Viewer, *, keys: bool) -> None:
    prepare(viewer)

    def press(target: Locator) -> None:
        if keys:
            viewer.tab_to(page, target, most=240)
            page.keyboard.press("Enter")
        else:
            target.click()

    for who in (RADIO, "nxdn-radio::EX-101"):
        visit(page, viewer, f"#/identity?id={who}")
        expect(page.locator(".sum")).to_be_visible()
        start = page.get_by_role("button", name="Group identities", exact=True)
        expect(start, "Identity has no grouping action").to_be_visible()
        press(start)
        name = page.get_by_label("Entity name")
        if keys:
            viewer.tab_to(page, name)
            page.keyboard.type("Example pair")
        else:
            name.fill("Example pair")
        press(page.get_by_role("dialog").get_by_role("button", name="Save", exact=True))
        expect(page.get_by_text("Entity: Example pair", exact=True)).to_be_visible()

    press(page.get_by_role("link", name="DMR radio: EX-101", exact=True))
    expect(page.get_by_role("link", name="NXDN radio: EX-101", exact=True)).to_be_visible()
    press(page.get_by_text("Who talks to whom", exact=True))
    expect(page.get_by_role("list", name="Direction of contact")).to_contain_text(
        "34 sent, 0 received"
    )


def check(page: Page, viewer: Viewer) -> None:
    group(page, viewer, keys=False)


def keyboard(page: Page, viewer: Viewer) -> None:
    group(page, viewer, keys=True)
