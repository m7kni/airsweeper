"""Review an invented family, leave out the weakest burst, then tag the rest."""

from playwright.sync_api import Page, expect

from tools.viewer.check_edits import activate
from tools.viewer.check_search import prepare, visit
from tools.viewer.run import Viewer

EDITS = True


def exercise(page: Page, viewer: Viewer, keys: bool) -> None:
    prepare(viewer)
    visit(page, viewer, "#/unknown")
    press = activate(page, viewer, keys)

    def button(label: str):
        return page.get_by_role("button", name=label, exact=True)

    def family():
        return page.get_by_role("listitem").filter(has_text="Symbols/s1200").get_by_role("link")

    press(family())
    checks = page.get_by_role("checkbox", name="Keep")
    expect(checks).to_have_count(9)
    group = page.url
    press(checks.last)
    press(button("Split omitted"))
    preview = page.get_by_role("dialog")
    expect(preview).to_contain_text("Split 1 from")
    press(button("Save"))
    expect(checks).to_have_count(1)
    press(page.get_by_role("link", name="Merge whole group"))
    target = (
        page.get_by_role("listitem")
        .filter(has_text="Symbols/s1200")
        .get_by_role("button", name="Merge here")
    )
    press(target)
    expect(preview).to_contain_text("Merge 1 from")
    press(button("Save"))
    expect(checks).to_have_count(9)
    page.keyboard.press("u")
    expect(checks).to_have_count(8)
    page.keyboard.press("u")
    expect(checks).to_have_count(9)
    press(checks.last)
    press(button("Tag once"))
    expect(preview).to_contain_text("Tag 8 from")
    page.keyboard.insert_text("Example family")
    page.keyboard.press("Enter")
    expect(preview).to_have_count(0)
    tagged = viewer.pg.execute("""SELECT e.snr_db FROM viewer.item_tag u JOIN radio.recording r ON r.uid=u.recording
        JOIN radio.event e ON e.recording_id=r.id AND e.event_key=u.key WHERE u.name='Example family' ORDER BY 1""").fetchall()
    assert tagged == [(n,) for n in range(8, 30, 3)], tagged
    press(page.get_by_role("link", name="Make a rule", exact=True))
    expect(page.get_by_role("textbox", name="Rule name")).to_be_visible()
    assert "type=unknown" in page.url and "modulation=fsk" in page.url
    visit(page, viewer, "#/unknown")
    expect(family()).to_be_visible()
    if keys:
        press(family())
        expect(checks).to_have_count(9)
        assert page.url == group


def check(page: Page, viewer: Viewer) -> None:
    exercise(page, viewer, False)


def keyboard(page: Page, viewer: Viewer) -> None:
    exercise(page, viewer, True)
