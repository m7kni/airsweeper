"""Use the command palette to navigate by frequency and find saved library entries."""

import re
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
    viewer.pg.execute(
        "INSERT INTO viewer.edit(kind,subject,value,source) VALUES('saved_search',%s,%s,'hand')",
        (str(uuid4()), Jsonb({"name": "Bench view", "filters": {"q": ["kettle"]}, "sort": None})),
    )
    [(recording,)] = viewer.pg.execute(
        "SELECT replace(uid::text, '-', '') FROM radio.recording WHERE path LIKE '%/evening.iq'"
    ).fetchall()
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

    for text in ("123456 kHz", "123.456 MHz"):
        enter(text)
        jump = box.get_by_role("link", name="Search 123.456 MHz")
        expect(jump, f"The command palette does not parse {text}").to_have_attribute(
            "href", "#/search?freq=123456000"
        )
    enter("1.234567891 GHz")
    expect(box.get_by_role("link", name="Search 1234.567891 MHz")).to_have_attribute(
        "href", "#/search?freq=1234567891"
    )
    enter("Bench")
    expect(box.get_by_role("link", name="Tag: Bench label")).to_have_attribute(
        "href", "#/search?tag=Bench+label"
    )
    expect(box.get_by_role("link", name="View: Bench view")).to_have_attribute(
        "href", "#/search?q=kettle"
    )
    enter(recording[:8])
    expect(box.get_by_role("link", name=re.compile(r"^Recording:"))).to_have_attribute(
        "href", f"#/recordings?recording={recording}"
    )
    enter("Bench collection")
    press(box.get_by_role("link", name="Collection: Bench collection"))
    expect(page.get_by_role("heading", name="Bench collection")).to_be_visible()


def check(page: Page, viewer: Viewer) -> None:
    exercise(page, viewer, keys=False)


def keyboard(page: Page, viewer: Viewer) -> None:
    exercise(page, viewer, keys=True)
