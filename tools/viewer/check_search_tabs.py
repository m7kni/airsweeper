"""Search scopes and loaded groups through Chromium and the real search copy."""

import re
from collections import defaultdict
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

from playwright.sync_api import Locator, Page, expect
from psycopg import Connection

from tools.viewer.check_export import fetch, keys
from tools.viewer.check_search import box, count, prepare, settled, shown, stored, visit
from tools.viewer.run import Viewer

EDITS = True
DECODED = "e.kind IN ('call','message')"
UNKNOWN = "e.kind='signal' AND p.name='unknown'"


def viewer_settings(folder: Path, pg: Connection) -> str:
    (folder / "search-plan.toml").write_text("""
[[band]]
name = "Example search band"
low_hz = 149999000
high_hz = 150000001
""")
    # A named observation remains a signal, but does not belong under Unknown signals.
    pg.execute("""
        UPDATE event SET protocol_id=(SELECT id FROM protocol WHERE name='pocsag')
        WHERE id=(SELECT min(id) FROM event WHERE kind='signal')
    """)
    return "reference_plan = 'search-plan.toml'\n"


def matches(page: Page, expected: list[str]) -> None:
    settled(page)
    expect(count(page)).to_have_text(f"{len(expected):,} items")
    assert shown(page) == expected[:50]


def exercise(page: Page, viewer: Viewer, *, keyboard_only: bool) -> None:
    def reach(target: Locator) -> None:
        if not target.evaluate("node => node === document.activeElement"):
            viewer.tab_to(page, target, most=320)

    def activate(target: Locator, key: str = "Enter") -> None:
        if keyboard_only:
            reach(target)
            page.keyboard.press(key)
        else:
            target.click()

    scopes = page.get_by_role("group", name="Search scope")

    def scope(name: str) -> Locator:
        return scopes.get_by_role("button", name=name, exact=True)

    def choose(name: str, expected: list[str]) -> None:
        target = scope(name)
        if keyboard_only:
            reach(scopes.locator('button[tabindex="0"]'))
            page.keyboard.press("Home")
            for _ in range(scopes.get_by_role("button").count()):
                if target.evaluate("node => node === document.activeElement"):
                    break
                page.keyboard.press("ArrowRight")
            expect(target).to_be_focused()
            page.keyboard.press("Enter")
        else:
            activate(target)
        expect(scope(name)).to_have_attribute("aria-pressed", "true")
        matches(page, expected)

    prepare(viewer)
    decoded, unknown, frames, all_ = (
        stored(viewer, where) for where in (DECODED, UNKNOWN, "e.kind='frame'", "TRUE")
    )
    assert len(decoded) > 100 and len(frames) > 50 and unknown
    visit(page, viewer)
    settled(page)
    assert shown(page) == decoded[:50], "Fresh Search includes non-decoded items"
    matches(page, decoded)
    expect(scope("Calls and Messages")).to_have_attribute("aria-pressed", "true")

    # Older viewers could save an entirely empty search, without a sort or a scope.
    response = page.request.post(
        f"{viewer.url}api/v1/edits/saved-searches",
        headers={"Origin": viewer.url.rstrip("/")},
        data={"name": "Example legacy view", "filters": {}, "sort": None},
    )
    assert response.ok
    saved = response.json()["saved"]
    assert saved["filters"] == {} and saved["sort"] is None
    ordinary = stored(viewer, "e.kind<>'frame'")
    bare, newest = viewer.url + "#/search", viewer.url + "#/search?sort=newest"
    page.keyboard.press("ControlOrMeta+k")
    legacy = page.get_by_role("dialog", name="Command palette").get_by_role(
        "link", name="View: Example legacy view"
    )
    activate(legacy)
    expect(page, "An empty saved view must not open bare Search").to_have_url(newest)
    matches(page, ordinary)
    page.go_back()
    expect(page).to_have_url(bare)
    matches(page, decoded)

    tags_url = "#/tags?tab=saved"
    visit(page, viewer, tags_url)
    legacy = page.get_by_role("link", name="Example legacy view", exact=True)
    bookmark = legacy.get_attribute("href")
    assert bookmark and parse_qs(urlsplit(bookmark).fragment.partition("?")[2])["saved"] == [
        saved["id"]
    ]
    activate(legacy)
    expect(page).to_have_url(newest)
    matches(page, ordinary)
    page.go_back()
    expect(page).to_have_url(viewer.url + tags_url)
    expect(legacy).to_be_visible()
    page.go_forward()
    expect(page).to_have_url(newest)
    matches(page, ordinary)
    visit(page, viewer, bookmark)
    expect(page).to_have_url(newest)
    page.reload()
    matches(page, ordinary)
    visit(page, viewer)
    matches(page, decoded)

    choose("Unknown signals", unknown)
    page.reload()
    matches(page, unknown)
    choose("Routine frames", frames)
    choose("All", all_)
    activate(page.get_by_role("button", name="Show more"))
    expect(page.locator("#view [data-key]")).to_have_count(100)
    assert shown(page) == all_[:100]
    all_url = page.url
    page.go_back()
    matches(page, frames)
    page.go_forward()
    expect(page).to_have_url(all_url)
    expect(scope("All")).to_have_attribute("aria-pressed", "true")
    expect(page.locator("#view [data-key]")).to_have_count(100)
    assert shown(page) == all_[:100]

    group = page.get_by_role("combobox", name="Group loaded items")
    table = page.get_by_role("table", name="Grouped search results")

    def groups(mode: str, limit: int) -> None:
        expected_groups = defaultdict(list)
        field = {"frequency": "e.freq_hz", "protocol": "p.name"}[mode]
        rows = viewer.pg.execute(
            f"""SELECT e.event_key,{field} FROM event e JOIN recording r ON r.id=e.recording_id
            JOIN protocol p ON p.id=e.protocol_id ORDER BY e.t DESC,e.uid DESC,r.uid DESC LIMIT %s""".encode(),
            (limit,),
        )
        for item, value in rows:
            expected_groups[value].append(item)
        expect(table.locator("[data-key]")).to_have_count(limit)
        expect(table.get_by_role("heading")).to_have_count(len(expected_groups))
        visible = table.locator("[data-key]").evaluate_all(
            "rows => rows.map(row => row.dataset.key)"
        )
        assert visible == [item for block in expected_groups.values() for item in block]
        expect(page.get_by_text("Only loaded items are grouped.")).to_be_visible()
        expect(count(page)).to_have_text(f"{len(all_):,} items")

    for key, mode in (("ArrowDown", "frequency"), ("End", "protocol")):
        if keyboard_only:
            reach(group)
            page.keyboard.press(key)
        else:
            group.select_option(mode)
        expect(group).to_have_value(mode)
        settled(page)
        groups(mode, 50)
    activate(page.get_by_role("button", name="Show more"))
    groups("protocol", 100)

    if not keyboard_only:
        action = page.get_by_role("button", name=f"Export {len(all_):,} matches", exact=True)
        expect(action).to_be_visible()
        assert set(keys(fetch(page, f"Export {len(all_):,} matches", "json"))) == set(all_)
    pick = page.get_by_role("checkbox", name="Select:", exact=False).first
    activate(pick, "Space")
    expect(pick).to_be_checked()
    expect(page.get_by_role("button", name="Export 1 item", exact=True)).to_be_visible()
    page.reload()
    expect(pick).to_be_checked()
    groups("protocol", 100)

    activate(page.get_by_role("button", name="Save this search"))
    save = page.get_by_role("dialog", name="Save this search")
    expect(save.get_by_role("textbox", name="Name")).to_be_focused()
    page.keyboard.insert_text("Example search scope")
    activate(save.get_by_role("button", name="Save", exact=True))
    expect(save).to_be_hidden()
    visit(page, viewer)
    activate(page.get_by_role("button", name="Saved views"))
    activate(
        page.get_by_role("dialog", name="Saved views").get_by_role(
            "link", name="Example search scope"
        )
    )
    matches(page, all_)

    # Old direct URLs still have the ordinary scope; named observations are not Unknown.
    visit(page, viewer, "#/search?type=pocsag")
    matches(page, stored(viewer, "p.name='pocsag' AND e.kind<>'frame'"))
    visit(page, viewer, "#/map?tab=list")
    activate(page.get_by_role("link", name="Open in Search"))
    expect(page).to_have_url(re.compile(r"[?&]has=position(?:&|$)"))
    matches(page, stored(viewer, "e.kind IN ('message','frame') AND p.name='aprs'"))

    visit(page, viewer)
    band = page.get_by_role("combobox", name="Band preset", exact=True)
    expect(band.get_by_role("option", name="Example search band", exact=True)).to_be_attached()
    if keyboard_only:
        reach(band)
        page.keyboard.press("ArrowDown")
    else:
        band.select_option(label="Example search band")
    expect(page).to_have_url(re.compile(r"[?&]freq=149999000\.\.150000001(?:&|$)"))
    expect(band).to_have_value("149999000..150000001")
    matches(
        page, stored(viewer, "e.kind<>'frame' AND e.freq_hz>=149999000 AND e.freq_hz<150000001")
    )

    # A tab may constrain the kinds, but cannot ungroup the text or drop its exclusions.
    text = "(kind:signal OR type:pocsag) -check:failed"
    visit(page, viewer, "#/search?" + urlencode({"q": text}))
    choose(
        "Calls and Messages",
        stored(viewer, f"{DECODED} AND p.name='pocsag' AND e.checked<>'failed'"),
    )
    expect(box(page)).to_have_value(text)
    alert = page.get_by_role("link", name="Create alert")
    assert parse_qs(urlsplit(alert.get_attribute("href") or "").fragment.partition("?")[2]) == {
        "kind": ["call", "message"],
        "q": [text],
        "tab": ["new"],
    }

    # Search, including its relative days, receives the viewer's selected clock.
    clock = page.get_by_role("combobox", name="Times in")
    if keyboard_only:
        reach(clock)
        page.keyboard.press("End")
    else:
        clock.select_option("UTC")
    expect(clock).to_have_value("UTC")
    with page.expect_request(
        lambda request: urlsplit(request.url).path == "/api/v1/search"
    ) as sent:
        visit(page, viewer, "#/search?q=on%3Atoday")
    assert parse_qs(urlsplit(sent.value.url).query)["zone"] == ["UTC"]


def check(page: Page, viewer: Viewer) -> None:
    exercise(page, viewer, keyboard_only=False)


def keyboard(page: Page, viewer: Viewer) -> None:
    exercise(page, viewer, keyboard_only=True)
