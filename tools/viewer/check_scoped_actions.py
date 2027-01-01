"""Use the same result actions on Search, Calls and Messages without widening their targets."""

from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import Locator, Page, expect

from tests.viewer.data import calls, messages, servers
from tools.viewer.check_calls import load
from tools.viewer.check_edits import activate
from tools.viewer.check_messages import listed
from tools.viewer.check_search import prepare, visit
from tools.viewer.run import Viewer, _run

EDITS = True
TAG = "Review later"
GROUP = "Do something with the items"


def action(page: Page, name: str) -> Locator:
    return page.get_by_role("group", name=GROUP).get_by_role("button", name=name, exact=True)


def tagged(viewer: Viewer, name: str) -> set[tuple[str, str, str]]:
    return {
        (key, rec.hex, source)
        for key, rec, source in viewer.pg.execute(
            "SELECT key,recording,source FROM viewer.item_tag WHERE name=%s", (name,)
        ).fetchall()
    }


def exercise(page: Page, viewer: Viewer, keyboard_only: bool) -> None:
    extra = calls.lamp(63, "short", source="EX-301", seconds=0.5)
    load(viewer, *calls.recordings(extra))
    with TemporaryDirectory() as folder:
        recording, messages_at = messages.load(viewer.pg, Path(folder))
    prepare(viewer)
    calls_at = {
        second: (key, rec.hex)
        for second, key, rec in viewer.pg.execute(
            """SELECT extract(second FROM e.t),e.event_key,r.uid FROM call c JOIN event e ON e.id=c.event_id
            JOIN recording r ON r.id=e.recording_id WHERE r.radio='EX-Receiver-1'
            AND e.t >= '2025-07-10T17:00:00Z' AND e.t < '2025-07-10T17:00:08Z'"""
        ).fetchall()
    }
    assert set(calls_at) == {1, 3, 7}
    eligible_calls = [calls_at[7], calls_at[1]]
    dates = "from=2025-07-10T17:00:00Z&to=2025-07-10T17:00:08Z"
    pages = [(messages_at[i], recording) for i in (14, 7)]
    pager = f"recording={recording}&type=pocsag&check=passed"
    press = activate(page, viewer, keyboard_only, most=300)
    picker = page.locator("#view .pick input")
    for name, address, scope, matches in (
        (
            "Calls",
            f"#/calls?tab=calls&type=dmr&{dates}",
            {"kind": ["call"], "call_visibility": ["visible"]},
            eligible_calls,
        ),
        ("Messages", f"#/messages?tab=pages&{pager}", {"message_group": ["pages"]}, pages),
        ("Search", f"#/search?message_group=pages&{pager}", {}, pages),
    ):
        visit(page, viewer, address)
        assert listed(page, 2) == matches
        add = action(page, "Add selected to collection")
        expect(add).to_have_count(0)
        for pick in (picker.nth(1), picker.nth(0)):
            press(pick)
            expect(pick).to_be_checked()
        expect(add, f"{name} lacks Add selected to collection").to_be_visible()
        expect(action(page, "Make a rule")).to_have_count(0)
        expect(action(page, "Follow")).to_have_count(0)
        press(add)
        book = page.get_by_role("dialog", name="Add to collection")
        title = f"{name} evidence"
        book.get_by_label("Collection name").fill(title)
        press(book.get_by_role("button", name="Save", exact=True))
        expect(page.get_by_role("heading", name=title)).to_be_visible()
        [(saved,)] = viewer.pg.execute(
            "SELECT value FROM viewer.edit WHERE kind='collection' AND value->>'name'=%s", (title,)
        ).fetchall()
        assert [(one["key"], one["recording"]) for one in saved["items"]] == matches[::-1]

        visit(page, viewer, address)
        press(action(page, "Make a rule"))
        given = parse_qs(urlsplit(page.url).fragment.partition("?")[2])
        expected = parse_qs(address.partition("?")[2]) | scope
        expected.pop("tab", None)
        assert given == expected | {"tab": ["new"]}
        tag = f"{name} check"
        page.get_by_label("Rule name").fill(tag)
        applied_tag = TAG if name == "Messages" else tag
        page.get_by_label("Tag to apply").fill(applied_tag)
        save = page.get_by_role("button", name="Save rule")
        expect(save).to_be_disabled()
        press(page.get_by_role("button", name="Preview", exact=True))
        expect(save).to_be_enabled()
        assert not tagged(viewer, applied_tag), "Preview must not write tags"
        press(save)
        expect(page.get_by_text(f"{tag} · v1", exact=True)).to_be_visible()
        assert {(key, rec) for key, rec, _ in tagged(viewer, applied_tag)} == set(matches)

        visit(page, viewer, address)
        press(action(page, "Follow"))
        dialog = page.get_by_role("dialog", name="Follow these filters")
        dialog.get_by_label("Name").fill(name)
        press(dialog.get_by_role("button", name="Follow", exact=True))
        following = page.get_by_role("combobox", name="Following", exact=True)
        expect(following).to_be_visible()
        reply = page.request.get(f"{viewer.url}api/v1/follows/{following.input_value()}")
        assert reply.ok
        assert {(one["key"], one["rec"]) for one in reply.json()["items"]} == set(matches)

    # Give the same tag to these pages, a normal text message and both target calls.
    outside = (messages_at[3], recording)
    hand = {(key, rec, "hand") for key, rec in [*pages, outside, *eligible_calls]}
    all_tagged = hand | tagged(viewer, TAG)
    response = page.request.post(
        f"{viewer.url}api/v1/changes",
        headers={"Origin": viewer.url.rstrip("/")},
        data={
            "kind": "tag",
            "tag": TAG,
            "value": True,
            "items": [{"key": key, "recording": rec} for key, rec, _ in hand],
        },
    )
    assert response.ok
    for address, selection, removed in (
        (f"#/messages?tab=pages&{pager}", (), pages),
        (f"#/calls?tab=calls&type=dmr&{dates}", (0,), eligible_calls[:1]),
        (f"#/search?message_group=pages&{pager}", (1, 0), pages),
    ):
        visit(page, viewer, address)
        listed(page, 2)
        for index in selection:
            press(picker.nth(index))
        press(action(page, "Tag" if len(selection) == 1 else "Tag 2 items"))
        press(page.get_by_role("button", name="Remove a tag", exact=True))
        dialog = page.get_by_role("dialog", name="Remove a tag")
        tag = dialog.get_by_role("combobox", name="Tag", exact=True)
        tag.wait_for()
        tag.press("r")  # Native select by the first letter.
        expect(tag).to_have_value(TAG)
        assert tagged(viewer, TAG) == all_tagged, "Opening removal must not change tags"
        press(dialog.get_by_role("button", name="Remove tag", exact=True))
        toast = page.locator("#toast")
        expect(toast).to_contain_text(f"{len(removed)} of {len(removed)} changed")
        assert tagged(viewer, TAG) == all_tagged - {(key, rec, "hand") for key, rec in removed}
        press(toast.get_by_role("button", name="Undo"))
        expect(toast).to_contain_text(f"{len(removed)} of {len(removed)} undone")
        assert tagged(viewer, TAG) == all_tagged

    # A conversation could include calls outside the time range. Do not offer query-wide
    # removal on that grouped target, although the ordinary Tag action still works there.
    visit(page, viewer, f"#/calls?type=dmr&{dates}")
    press(action(page, "Tag all matches"))
    tag_all = page.get_by_role("dialog")
    expect(tag_all.get_by_role("button", name="Add tag", exact=True)).to_be_visible()
    expect(tag_all.get_by_role("button", name="Remove a tag", exact=True)).to_have_count(0)
    press(tag_all.get_by_role("button", name="Cancel", exact=True))

    # A separate reader with no editing connection sees the same list but cannot change it.
    with (
        TemporaryDirectory() as folder,
        servers.viewer(Path(folder), servers.as_reader(viewer.pg.info.dsn)) as url,
    ):
        read = Viewer(url, viewer.theme, viewer.pg)
        read.expected.add("403 for /api/v1/follows")
        read.expected.add("403 for /api/v1/search/freeze")
        browser = page.context.browser
        assert browser
        _run(
            lambda reader, own: readonly(
                reader, own, f"#/messages?tab=pages&{pager}", keyboard_only
            ),
            "keyboard" if keyboard_only else "check",
            browser,
            read,
            None,
        )
    assert tagged(viewer, TAG) == all_tagged
    assert viewer.pg.execute("SELECT count(*) FROM viewer.follow").fetchone() == (3,)


def readonly(page: Page, viewer: Viewer, address: str, keyboard_only: bool) -> None:
    press = activate(page, viewer, keyboard_only, most=300)
    visit(page, viewer, address)
    listed(page, 2)
    press(action(page, "Tag 2 items"))
    expect(page.locator("#toast")).to_contain_text("Editing is not set up")
    press(action(page, "Follow"))
    dialog = page.get_by_role("dialog", name="Follow these filters")
    dialog.get_by_label("Name").fill("Not written")
    press(dialog.get_by_role("button", name="Follow", exact=True))
    expect(dialog.get_by_role("alert")).to_contain_text("Editing is not set up")
    press(dialog.get_by_role("button", name="Cancel", exact=True))
    press(action(page, "Make a rule"))
    expect(page.locator("main")).to_contain_text("Editing is not set up.")
    expect(page.get_by_role("button", name="Save rule")).to_have_count(0)
    visit(page, viewer, address)
    press(page.locator("#view .pick input").first)
    press(action(page, "Add selected to collection"))
    expect(page.locator("#toast")).to_contain_text("This viewer is read only.")
    expect(page.get_by_role("dialog")).to_have_count(0)
    press(action(page, "Tag"))
    with page.expect_response(
        lambda reply: urlsplit(reply.url).path == "/api/v1/edits/tags"
    ) as sent:
        press(page.get_by_role("button", name="Remove a tag", exact=True))
    assert sent.value.ok and not sent.value.json()["writable"]
    expect(page.get_by_role("dialog")).to_have_count(0)


def check(page: Page, viewer: Viewer) -> None:
    exercise(page, viewer, False)


def keyboard(page: Page, viewer: Viewer) -> None:
    exercise(page, viewer, True)
