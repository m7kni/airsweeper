"""Use the command palette to navigate by frequency and find saved library entries."""

from uuid import uuid4

from playwright.sync_api import Page, expect
from psycopg.types.json import Jsonb

from tools.viewer.check_edits import activate
from tools.viewer.check_search import prepare, visit
from tools.viewer.run import Viewer

EDITS = True


def exercise(page: Page, viewer: Viewer, *, keys: bool) -> None:
    prepare(viewer)
    book = str(uuid4())
    viewer.pg.execute(
        "INSERT INTO viewer.edit(kind,subject,value,source) VALUES('collection',%s,%s,'hand')",
        (book, Jsonb({"revision": str(uuid4()), "name": "Bench collection", "items": []})),
    )
    viewer.pg.execute("INSERT INTO viewer.tag(name) VALUES('Bench label')")
    visit(page, viewer, "#/catalogue")
    expect(page.get_by_role("searchbox", name="Find a signal")).to_be_visible()
    page.keyboard.press("ControlOrMeta+k")
    box = page.get_by_role("dialog", name="Command palette")
    expect(box).to_be_visible()
    press = activate(page, viewer, keys)
    search = box.get_by_role("searchbox", name="Find a command")

    def enter(value: str) -> None:
        if keys:
            expect(search).to_be_focused()
            page.keyboard.press("ControlOrMeta+a")
            page.keyboard.type(value)
        else:
            search.fill(value)

    enter("123456 kHz")
    jump = box.get_by_role("link", name="Search 123.456 MHz")
    assert jump.count() == 1, "The command palette does not parse kHz"
    expect(jump).to_have_attribute("href", "#/search?freq=123456000")
    enter("1.234567891 GHz")
    expect(box.get_by_role("link", name="Search 1234.567891 MHz")).to_have_attribute(
        "href", "#/search?freq=1234567891"
    )
    enter("Bench")
    expect(box.get_by_role("link", name="Tag: Bench label")).to_have_attribute(
        "href", "#/search?tag=Bench+label"
    )
    press(box.get_by_role("link", name="Collection: Bench collection"))
    expect(page.get_by_role("heading", name="Bench collection")).to_be_visible()


def check(page: Page, viewer: Viewer) -> None:
    exercise(page, viewer, keys=False)


def keyboard(page: Page, viewer: Viewer) -> None:
    exercise(page, viewer, keys=True)
