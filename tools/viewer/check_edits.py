"""Edit invented items in the real viewer, also with the keyboard and a second browser profile."""

from __future__ import annotations

import os
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import parse_qsl, urlencode

from playwright.sync_api import Locator, Page, expect

from tests.viewer.data import servers
from tools.viewer.check_player import until
from tools.viewer.check_search import prepare, rows, settled, visit
from tools.viewer.run import HEIGHT, NOTE_POINTER, WIDTH, Viewer, _watch

PAGERS = "#/search?kind=message&type=pocsag&sort=-t"
NAME = "Example radio"
TAG = "Review first"


@contextmanager
def profile(
    page: Page, viewer: Viewer, keyboard_only: bool, *, second: bool = False
) -> Iterator[Page]:
    browser = page.context.browser
    assert browser
    with browser.new_context(
        viewport={"width": WIDTH, "height": HEIGHT}, color_scheme=viewer.theme
    ) as context:
        pointer: list[str] = []
        context.expose_function("notePointer", pointer.append)
        context.add_init_script(NOTE_POINTER)
        context.set_default_timeout(5000)
        faults = _watch(context, viewer.url, {"409 for /api/v1/changes"} if second else set())
        try:
            yield context.new_page()
        finally:
            assert not faults, "; ".join(faults)
            assert not keyboard_only or not pointer, (
                f"the keyboard path used the pointer: {pointer}"
            )


def shot(page: Page, viewer: Viewer, name: str, keyboard_only: bool) -> None:
    if folder := os.getenv("EDIT_SHOTS"):
        where = Path(folder)
        where.mkdir(parents=True, exist_ok=True)
        page.screenshot(
            path=where
            / f"edits-{viewer.theme}-{'keys' if keyboard_only else 'pointer'}-{name}.png",
            full_page=True,
        )


def activate(
    page: Page, viewer: Viewer, keyboard_only: bool, *, most: int = 200
) -> Callable[[Locator], None]:
    def run(target: Locator) -> None:
        target.wait_for()
        if keyboard_only:
            if not target.evaluate("node => node === document.activeElement"):
                viewer.tab_to(page, target, most=most)
            page.keyboard.press("Space" if target.get_attribute("type") == "checkbox" else "Enter")
        else:
            target.click()

    return run


def tags_now(viewer: Viewer) -> set[tuple]:
    return set(
        viewer.pg.execute(
            "SELECT key,recording FROM viewer.item_tag WHERE name=%s", (TAG,)
        ).fetchall()
    )


def bulk_tag(page: Page, viewer: Viewer, keys: bool) -> None:
    press = activate(page, viewer, keys)
    visit(page, viewer, PAGERS)
    settled(page)
    press(page.get_by_role("checkbox", name="Check failed", exact=True))
    expect(page.locator("#view .count")).to_have_text("15 items")
    expected = set(
        viewer.pg.execute(
            """SELECT e.event_key,r.uid FROM radio.event e JOIN radio.recording r ON r.id=e.recording_id
        JOIN radio.protocol p ON p.id=e.protocol_id
        WHERE p.name='pocsag' AND e.kind='message' AND e.checked='failed'"""
        ).fetchall()
    )
    assert len(expected) == 15
    press(page.get_by_role("button", name="Tag 15 items"))
    dialog = page.get_by_role("dialog", name="Tag 15 items")
    expect(dialog).to_contain_text("Only these 15 items will change.")
    expect(dialog).to_contain_text("Check failed")
    shot(page, viewer, "bulk", keys)

    # Two items trade check states while we read the confirmation. Neither joins or leaves the list.
    outside = viewer.pg.execute(
        """SELECT e.event_key,r.uid FROM radio.event e JOIN radio.recording r ON r.id=e.recording_id
        JOIN radio.protocol p ON p.id=e.protocol_id
        WHERE p.name='pocsag' AND e.kind='message' AND e.checked='passed' ORDER BY e.id LIMIT 1"""
    ).fetchone()
    inside = min(expected)
    for state, (key, rec) in (("failed", outside), ("passed", inside)):
        viewer.pg.execute(
            "UPDATE radio.event SET checked=%s WHERE event_key=%s AND recording_id=(SELECT id FROM radio.recording WHERE uid=%s)",
            (state, key, rec),
        )
    page.evaluate("""() => {
      const status = document.querySelector('dialog [role=status]');
      window.progress = [];
      const watch = new MutationObserver(() => window.progress.push(status.textContent));
      watch.observe(status, { childList: true, subtree: true });
    }""")
    page.keyboard.insert_text(TAG)
    page.keyboard.press("Enter")
    toast = page.locator("#toast")
    expect(toast).to_contain_text("15 of 15 changed")
    assert any("of 15 checked" in line for line in page.evaluate("window.progress"))
    assert tags_now(viewer) == expected
    for state, (key, rec) in (("passed", outside), ("failed", inside)):
        viewer.pg.execute(
            "UPDATE radio.event SET checked=%s WHERE event_key=%s AND recording_id=(SELECT id FROM radio.recording WHERE uid=%s)",
            (state, key, rec),
        )
    press(toast.get_by_role("button", name="Undo"))
    expect(toast).to_contain_text("15 of 15 undone")
    assert not tags_now(viewer)

    press(page.get_by_role("link", name="Tags and rules", exact=True).first)
    press(page.get_by_role("link", name="History", exact=True))
    redo = page.get_by_role("button", name=f"Redo: Tag: {TAG}")
    undo = page.get_by_role("button", name=f"Undo: Tag: {TAG}")
    press(redo)
    expect(undo).to_be_visible()
    press(undo)
    expect(redo).to_be_visible()
    assert not tags_now(viewer)
    press(redo)
    expect(undo).to_be_visible()
    page.keyboard.press("u")
    expect(redo).to_be_visible()
    assert not tags_now(viewer)
    press(redo)
    expect(undo).to_be_visible()
    assert tags_now(viewer) == expected
    shot(page, viewer, "history", keys)
    press(page.get_by_role("link", name="Tags", exact=True))
    expect(page.get_by_role("link", name=TAG)).to_be_visible()
    shot(page, viewer, "tags", keys)


def long_tag(page: Page, viewer: Viewer, keys: bool) -> None:
    visit(page, viewer, PAGERS)
    settled(page)
    activate(page, viewer, keys)(rows(page).first)
    expect(page.locator("#panel h2").first).to_be_visible()
    page.keyboard.press("t")
    box = page.get_by_role("dialog").get_by_role("textbox", name="Tag")
    box.wait_for()
    tag = "Review " * 17 + "📻"
    page.keyboard.insert_text(tag)
    assert box.input_value() == tag, f"Kept {len(box.input_value())} of 120 characters"
    page.keyboard.insert_text("x")
    assert box.input_value() == tag + "x"
    assert not box.evaluate("input => input.checkValidity()")
    page.keyboard.press("Backspace")
    shot(page, viewer, "long-tag", keys)
    page.keyboard.press("Enter")
    panel = page.locator("#panel")
    expect(panel).to_contain_text(tag)
    page.reload()
    expect(panel).to_contain_text(tag)
    shot(page, viewer, "saved-tag", keys)


def partial_tag(page: Page, viewer: Viewer, keys: bool) -> None:
    press = activate(page, viewer, keys)
    visit(page, viewer, f"{PAGERS}&check=failed")
    settled(page)
    picked = page.locator("#view .rows .pick input")
    for one in (picked.nth(0), picked.nth(1)):
        press(one)
    missing, recording = (picked.nth(1).get_attribute("value") or "").split()
    press(page.get_by_role("button", name="Tag 2 items"))
    expect(page.get_by_role("dialog")).to_contain_text("Only these 2 items will change.")

    replacement = "f" * 64

    # Reprocessing replaced an item at another frequency, which cannot be linked automatically.
    def move(old: str, new: str, by: int) -> None:
        viewer.pg.execute(
            """UPDATE radio.event SET event_key_bytes=decode(%s,'hex'),freq_hz=freq_hz+%s WHERE event_key=%s
            AND recording_id=(SELECT id FROM radio.recording WHERE uid=%s)""",
            (new, by, old, recording),
        )

    move(missing, replacement, 1000)
    try:
        page.keyboard.insert_text("Try those again")
        page.keyboard.press("Enter")
        toast = page.locator("#toast")
        expect(toast).to_contain_text("1 of 2 changed; 1 failed")
        expect(toast.get_by_role("button", name="Undo")).to_be_visible()
        press(toast.get_by_role("button", name="See History"))
        expect(page.get_by_text("This item is not in the search copy now.")).to_be_visible()
        expect(page.get_by_role("link", name=f"Item {missing[:12]}…")).to_be_visible()
        shot(page, viewer, "failure", keys)
    finally:
        move(replacement, missing, -1000)
    press(page.get_by_role("button", name="Retry failed items: Tag: Try those again"))
    expect(page.locator("#toast")).to_contain_text("2 of 2 changed")
    assert viewer.pg.execute(
        "SELECT count(*) FROM viewer.item_tag WHERE name='Try those again'"
    ).fetchone() == (2,)


def save_search(page: Page, viewer: Viewer, keys: bool) -> None:
    press = activate(page, viewer, keys)
    visit(page, viewer, f"{PAGERS}&check=failed&tag=Review+first&mode=fuzzy")
    settled(page)
    expected = page.url
    press(page.get_by_role("button", name="Save this search"))
    page.keyboard.insert_text("Failed pages")
    page.keyboard.press("Enter")
    expect(page.locator("#toast")).to_contain_text("Search saved")
    press(page.get_by_role("link", name="Tags and rules", exact=True).first)
    press(page.get_by_role("link", name="Saved searches", exact=True))
    saved = page.get_by_role("link", name="Failed pages", exact=True)
    saved.wait_for()
    assert (saved.get_attribute("href") or "").startswith("#/tags?saved=")
    shot(page, viewer, "saved", keys)
    press(saved)
    settled(page)
    assert sorted(parse_qsl(page.url.split("?", 1)[1])) == sorted(
        parse_qsl(expected.split("?", 1)[1])
    )
    expect(page.locator("#view .count")).to_have_text("15 items")


def correct_and_name(page: Page, viewer: Viewer, keys: bool) -> str:
    press = activate(page, viewer, keys)
    visit(page, viewer, "#/search?kind=message&id=dmr-radio%3A%3AEX-101")
    settled(page)
    press(rows(page).first)
    item_url = page.url.removeprefix(viewer.url)
    panel = page.get_by_role("complementary", name="Details")
    press(panel.get_by_role("button", name="Correct", exact=True))
    original = panel.get_by_role("heading", level=2).text_content() or ""
    form = page.get_by_role("dialog", name="Correct this item")
    words = form.get_by_role("textbox", name="Corrected value")
    expect(words).to_be_focused()
    page.keyboard.insert_text("Invented reviewed wording")
    page.keyboard.press("Enter")
    expect(words).to_have_value("Invented reviewed wording\n")
    press(form.get_by_role("button", name="Save", exact=True))
    corrected = panel.get_by_role("table").filter(has_text="The decoder said")
    expect(corrected).to_contain_text(original)
    expect(corrected).to_contain_text("Invented reviewed wording")
    activity = page.get_by_role("link", name="All activity of EX-101 on DMR radio", exact=True)
    expect(panel.get_by_role("link", name="All activity of EX-101 on DMR radio")).to_be_visible()
    radio = panel.get_by_role("definition").filter(has=activity)
    rename = page.get_by_role("button", name="Name EX-101 on DMR radio", exact=True)
    expect(radio.filter(has=rename), "Name and activity must share one radio row").to_have_count(1)
    shot(page, viewer, "item", keys)
    radio.scroll_into_view_if_needed()
    shot(page, viewer, "radio", keys)
    press(rename)
    page.keyboard.insert_text(NAME)
    page.keyboard.press("Enter")
    expect(panel.get_by_role("link", name=f"{NAME} (EX-101)")).to_be_visible()
    press(page.get_by_role("link", name="Tags and rules", exact=True).first)
    press(page.get_by_role("link", name="Names", exact=True))
    expect(page.get_by_role("table", name="Names")).to_contain_text(NAME)
    shot(page, viewer, "names", keys)
    press(page.get_by_role("link", name="All activity of EX-101 on DMR radio", exact=True))
    expect(page.get_by_role("heading", name="One radio or device", level=1)).to_be_visible()
    press(page.get_by_role("link", name="Tags and rules", exact=True).first)
    press(page.get_by_role("link", name="Corrections", exact=True))
    expect(page.get_by_role("link", name="Open item")).to_be_visible()
    shot(page, viewer, "corrections", keys)
    for q in ['correction:"reviewed wording"', f'text:"{original}"']:
        visit(page, viewer, "#/search?" + urlencode({"q": q}))
        settled(page)
        assert rows(page).count() >= 1
        expect(
            page.locator(f"#view [data-key='{item_url.split('item=')[1].split('&')[0]}']")
        ).to_be_visible()
    return item_url


def two_browsers(page: Page, second: Page, viewer: Viewer, item_url: str, keys: bool) -> None:
    for browser in (page, second):
        visit(browser, viewer, item_url)
        press = activate(browser, viewer, keys)
        press(browser.get_by_role("button", name="Add note", exact=True))
        browser.keyboard.insert_text("First browser" if browser is page else "Keep my draft")
    activate(page, viewer, keys)(page.get_by_role("dialog").get_by_role("button", name="Save"))
    expect(page.locator("#toast")).to_contain_text("1 of 1 changed")
    form = second.get_by_role("dialog", name="Edit the note")
    activate(second, viewer, keys)(form.get_by_role("button", name="Save"))
    expect(form.get_by_role("alert")).to_contain_text("changed in another window")
    expect(form.get_by_role("textbox", name="Note")).to_have_value("Keep my draft")
    second.keyboard.press("Escape")
    expect(page.get_by_text("First browser", exact=True)).to_be_visible()


def undo_older_change(page: Page, viewer: Viewer, keys: bool) -> None:
    press = activate(page, viewer, keys, most=250)
    visit(page, viewer, f"{PAGERS}&check=failed")
    settled(page)
    press(rows(page).first)
    star = page.get_by_role("button", name="Favourite", exact=True)
    press(star)
    expect(star).to_have_attribute("aria-pressed", "true")

    # History obscures the favourite with more than one API page of automatic or undone edits.
    viewer.pg.execute(
        """WITH made AS (
            INSERT INTO viewer.change_set(edit,source)
            SELECT jsonb_build_object('kind','name','subject','sensor::Example-'||n,'value','Example'),
                CASE WHEN n%2=0 THEN 'hand' ELSE 'worker' END
            FROM generate_series(1,105) n RETURNING seq,source,edit
        ) INSERT INTO viewer.change(change_set,kind,subject,source,after,result)
        SELECT seq,'name',edit->>'subject',source,edit->'value',
            CASE WHEN source='hand' THEN 'undone' ELSE 'done' END FROM made"""
    )
    toast = page.locator("#toast")
    press(toast.get_by_role("button", name="Undo"))
    expect(toast).to_contain_text("1 of 1 undone")
    expect(star).to_have_attribute("aria-pressed", "false")

    press(page.get_by_role("link", name="Tags and rules", exact=True).first)
    press(page.get_by_role("link", name="History", exact=True))
    older = page.get_by_role("button", name="Show older changes")
    details = page.locator('#view a[href*="change="]')
    older.wait_for()
    if keys:
        # Hold the real reply while Enter repeats on the same page of changes.
        page.evaluate("""() => {
            const real = window.fetch;
            const held = new Promise(resolve => { window.releaseHistory = () => {
                window.fetch = real;
                resolve();
            }; });
            window.historyRequests = 0;
            window.fetch = async (url, options) => {
                if (!new URL(url, location.href).pathname.endsWith('/changes')) return real(url, options);
                window.historyRequests++;
                const reply = await real(url, options);
                await held;
                return reply;
            };
        }""")
    press(older)
    if keys:
        until(page, "window.historyRequests > 0")
        page.keyboard.press("Enter")
        page.evaluate("releaseHistory()")
        assert page.evaluate("historyRequests") == 1, "requested the same History page twice"
        expect(details.nth(50)).to_be_focused()
    expect(details).to_have_count(100)
    shot(page, viewer, "older", keys)
    press(older)
    expect(older).to_have_count(0)
    if keys:
        expect(details.nth(100)).to_be_focused()
    expected = viewer.pg.execute("SELECT id FROM viewer.change_set ORDER BY seq DESC").fetchall()
    assert len(expected) == 106
    assert details.evaluate_all(
        "links => links.map(a => new URLSearchParams(a.hash.split('?')[1]).get('change'))"
    ) == [str(row[0]) for row in expected]
    press(page.get_by_role("link", name="Details: Favourite"))
    redo = page.get_by_role("button", name="Redo: Favourite", exact=True)
    undo = page.get_by_role("button", name="Undo: Favourite", exact=True)
    press(redo)
    expect(toast).to_contain_text("1 redone")
    press(undo)
    expect(toast).to_contain_text("1 of 1 undone")
    press(redo)
    expect(toast).to_contain_text("1 redone")
    expect(undo).to_be_visible()
    page.keyboard.press("u")
    expect(toast).to_contain_text("1 of 1 undone")
    expect(redo).to_be_visible()
    assert viewer.pg.execute("SELECT count(*) FROM viewer.favourite").fetchone() == (0,)
    page.keyboard.press("u")
    expect(toast).to_contain_text("There is nothing to undo.")


def favourites_on_back(page: Page, viewer: Viewer, keys: bool) -> None:
    press = activate(page, viewer, keys)
    visit(page, viewer, f"{PAGERS}&check=failed")
    settled(page)
    panel = page.get_by_role("complementary", name="Details")
    star = panel.get_by_role("button", name="Favourite", exact=True)
    for index in range(2):
        press(rows(page).nth(index))
        expect(star).to_have_attribute("aria-pressed", "false")
        press(star)
        expect(star).to_have_attribute("aria-pressed", "true")
        press(panel.get_by_role("button", name="Close details"))
    wanted = page.locator("#view .rows [data-key]").nth(0).get_attribute("data-key")
    undone = page.locator("#view .rows [data-key]").nth(1).get_attribute("data-key")

    visit(page, viewer, f"{PAGERS}&check=failed&has=favourite")
    total = page.locator("#view .count")
    expect(total).to_have_text("2 items")
    pick = page.locator(f'#view [data-key="{undone}"] .pick input')
    press(pick)
    expect(pick).to_be_checked()

    manage = page.get_by_role("link", name="Tags and rules", exact=True).first
    press(manage)
    expect(page.get_by_role("heading", name="Tags and rules", level=1)).to_be_visible()
    page.go_back()
    expect(total).to_have_text("2 items")
    expect(pick).to_be_checked()  # without an edit, Back keeps the list and its selection

    press(manage)
    press(page.get_by_role("link", name="History", exact=True))
    press(page.get_by_role("button", name="Undo: Favourite", exact=True).first)
    expect(page.locator("#toast")).to_contain_text("1 of 1 undone")
    page.go_back()
    expect(page.get_by_role("link", name="Tags", exact=True)).to_have_attribute(
        "aria-current", "page"
    )
    page.go_back()
    expect(total).to_have_text("1 item")
    expect(pick).to_have_count(0)
    expect(page.locator(f'#view [data-key="{wanted}"] .pick input')).not_to_be_checked()
    expect(page.get_by_text("With the selected items", exact=True)).to_have_count(0)


def exercise(page: Page, viewer: Viewer, keys: bool) -> None:
    prepare(viewer)
    # The shared runner stays read-only. Only this run's private database gets a writer.
    with TemporaryDirectory() as folder:
        scratch = Path(folder)
        write = scratch / "edit.dsn"
        write.write_text(viewer.pg.info.dsn)
        write.chmod(0o600)
        with servers.viewer(
            scratch, servers.as_reader(viewer.pg.info.dsn), "edit_dsn_file='edit.dsn'\n"
        ) as url:
            writable = replace(viewer, url=url)
            with (
                profile(page, writable, keys) as writer,
                profile(page, writable, keys, second=True) as second,
            ):
                undo_older_change(writer, writable, keys)
                favourites_on_back(writer, writable, keys)
                bulk_tag(writer, writable, keys)
                partial_tag(writer, writable, keys)
                save_search(writer, writable, keys)
                item_url = correct_and_name(writer, writable, keys)
                two_browsers(writer, second, writable, item_url, keys)
                visit(writer, writable, "#/tags?tab=review")
                expect(writer.get_by_text("Nothing needs a look", exact=True)).to_be_visible()
                shot(writer, writable, "review", keys)
                long_tag(writer, writable, keys)
    visit(page, viewer, "#/tags?tab=history")
    expect(page.get_by_text("Undo leaves later changes alone.")).to_be_visible()


def check(page: Page, viewer: Viewer) -> None:
    exercise(page, viewer, False)


def keyboard(page: Page, viewer: Viewer) -> None:
    exercise(page, viewer, True)
