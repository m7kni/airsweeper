"""The Messages lists, their filters and the places a selected message can lead."""

import re
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import Page, expect

from tests.viewer.data import messages
from tools.viewer.check_player import until
from tools.viewer.check_search import count, prepare, settled, visit
from tools.viewer.run import Viewer

PAGERS = "#/messages?type=pocsag&to=2025-10-27T00:00Z"
FILTERS = ("Address", "Function", "Speed (baud)", "Certainty", "Corrected bits")


def places(page: Page) -> list[tuple[str, str]]:
    """Read the shown keys and recordings from the same selection that a bulk action receives."""
    return [tuple(value.split(" ")) for value in page.locator("#view .pick input").evaluate_all(
        "boxes => boxes.map(box => box.value)"
    )]  # fmt: skip


def listed(page: Page, number: int) -> list[tuple[str, str]]:
    settled(page)
    expect(count(page)).to_have_text(f"{number} {'item' if number == 1 else 'items'}")
    if number:
        expect(page.get_by_text("That is everything.", exact=True)).to_be_visible()
    found = places(page)
    assert len(found) == number
    return found


def apply(page: Page, **inputs: str) -> None:
    form = page.get_by_role("form", name="Filter messages")
    for label, value in inputs.items():
        control = form.get_by_label(label, exact=True)
        if label in ("Check", "Identity role", "Match", "Time range"):
            control.select_option(value)
        else:
            control.fill(value)
    # The previous result can still have the same count while the new view is loading.
    with page.expect_response(lambda reply: urlsplit(reply.url).path == "/api/v1/messages") as sent:
        form.get_by_role("button", name="Apply filters").click()
    assert sent.value.ok


def failed_set(page: Page, viewer: Viewer) -> None:
    visit(page, viewer, PAGERS)
    settled(page)
    expect(count(page)).to_have_text("330 items")
    apply(page, Check="failed")
    failed = listed(page, 15)
    expected = viewer.pg.execute(
        """SELECT e.event_key,r.uid FROM event e JOIN recording r ON r.id=e.recording_id
        JOIN protocol p ON p.id=e.protocol_id JOIN document d ON d.event_id=e.id
        WHERE p.name='pocsag' AND e.checked='failed' AND e.t<'2025-10-27T00:00Z'
        ORDER BY e.t DESC,e.uid DESC,r.uid DESC"""
    )
    assert failed == [(key, rec.hex) for key, rec in expected]
    page.get_by_role("link", name="Open in Search").click()
    expect(page.get_by_role("heading", name="Search", level=1)).to_be_visible()
    assert listed(page, 15) == failed, "Open in Search did not preserve the exact failed set"


def pager_scope(page: Page, viewer: Viewer, recording: str, keys: dict[int, str]) -> None:
    start = f"#/messages?recording={recording}"
    pager = page.get_by_role("group", name="Pager filters")
    for scope, offsets in (
        ("", (10, 9, 6, 5, 4, 3, 2, 1)),
        ("&type=dmr-data", (10, 9)),
        ("&type=pocsag&type=dmr-data", (10, 9, 6, 5, 4, 3, 2, 1)),
    ):
        visit(page, viewer, start + scope)
        assert listed(page, len(offsets)) == [(keys[i], recording) for i in offsets]
        assert not pager.is_visible(), "Pager filters are shown outside a pager-only Messages list"
    apply(page, Words="Windmill", Match="exact", Check="passed")
    assert listed(page, 1) == [(keys[9], recording)]
    expect(pager).to_be_hidden()

    visit(page, viewer, start)
    apply(page, Words="type:pocsag,flex")
    assert listed(page, 6) == [(keys[i], recording) for i in range(6, 0, -1)]
    expect(pager).to_be_visible()


def pager_filters(page: Page, viewer: Viewer, recording: str, keys: dict[int, str]) -> None:
    start = f"#/messages?recording={recording}&type=pocsag"
    visit(page, viewer, start)
    assert listed(page, 6) == [(keys[i], recording) for i in range(6, 0, -1)]
    for check, ids in (("passed", (6, 5, 4, 3)), ("none", (2,)), ("failed", (1,))):
        apply(page, Check=check)
        assert listed(page, len(ids)) == [(keys[i], recording) for i in ids]
    on = dict(zip(FILTERS, map(str, messages.PAGER.values()), strict=True))
    for offset, (label, value) in enumerate(on.items(), 2):
        apply(page, **({"Check": ""} | dict.fromkeys(FILTERS, "") | {label: value}))
        assert listed(page, 5) == [(keys[i], recording) for i in range(6, 0, -1) if i != offset]
    apply(page, Check="failed", **on)
    picked = listed(page, 1)
    page.get_by_role("link", name="Open in Search").click()
    expect(page.get_by_role("heading", name="Search", level=1)).to_be_visible()
    retained = parse_qs(urlsplit(page.url).fragment.partition("?")[2])
    assert {
        f"field.{name}": [str(value)] for name, value in messages.PAGER.items()
    }.items() <= retained.items()
    assert listed(page, 1) == picked == [(keys[1], recording)]


def words(page: Page, viewer: Viewer, recording: str, keys: dict[int, str]) -> None:
    visit(page, viewer, f"#/messages?recording={recording}&type=pocsag")
    apply(page, Words="baskt", Check="failed", Function="1")
    expect(count(page)).to_have_text("0 items")
    page.get_by_role("button", name="Allow small spelling differences").click()
    expect(page.get_by_label("Match", exact=True)).to_have_value("fuzzy")
    assert listed(page, 1) == [(keys[1], recording)]
    page.get_by_role("link", name="Open in Search").click()
    expect(page.get_by_role("heading", name="Search", level=1)).to_be_visible()
    assert parse_qs(urlsplit(page.url).fragment.partition("?")[2]) == {
        "recording": [recording], "q": ["baskt"], "mode": ["fuzzy"], "message_group": ["messages"],
        "check": ["failed"], "field.function": ["1"], "type": ["pocsag"],
    }  # fmt: skip
    assert listed(page, 1) == [(keys[1], recording)]
    page.go_back()
    apply(page, Words="basket", Match="exact")
    assert listed(page, 1) == [(keys[1], recording)]
    apply(page, Words="baskt", Match="fuzzy")
    assert listed(page, 1) == [(keys[1], recording)]


def tuning(page: Page, viewer: Viewer, recording: str, keys: dict[int, str]) -> None:
    visit(page, viewer, f"#/messages?recording={recording}")
    page.get_by_role("link", name="Pager messages only").click()
    until(page, "() => new URLSearchParams(location.hash.split('?')[1]).has('type')")
    assert parse_qs(urlsplit(page.url).fragment.partition("?")[2])["type"] == [
        "pocsag",
        "flex",
        "ermes",
    ]
    apply(page, Check="passed", Function="1", **{"Speed (baud)": "1200", "Corrected bits": "0"})
    assert listed(page, 1) == [(keys[6], recording)]
    row = page.get_by_role("table", name="Messages", exact=True).get_by_role("row").last
    row.get_by_role("button").click()
    expect(row.get_by_text(re.compile(r"12:00:06\.123456"))).to_be_visible()
    expect(row.get_by_text("150.000207 MHz", exact=True)).to_be_visible()
    page.get_by_role("link", name="Batch checks").click()
    assert listed(page, 1) == [(keys[8], recording)]
    expect(page.get_by_role("group", name="Pager filters")).to_be_hidden()
    assert parse_qs(urlsplit(page.url).fragment.partition("?")[2]) == {
        "tab": ["batches"], "recording": [recording], "check": ["passed"],
    }  # fmt: skip


def other_lists(page: Page, viewer: Viewer, recording: str, keys: dict[int, str]) -> None:
    visit(page, viewer, f"#/messages?recording={recording}")
    assert listed(page, 8) == [(keys[i], recording) for i in (10, 9, 6, 5, 4, 3, 2, 1)]
    table = page.get_by_role("table", name="Messages", exact=True)
    incomplete = table.locator(f"tr[data-key='{keys[10]}']")
    for value in ("EX-M04", "EX-M05", "Incomplete", "No text assembled", "Header check passed"):
        expect(incomplete.get_by_text(value, exact=True)).to_be_visible()
    expect(table.get_by_text("Windmill ready", exact=True)).to_be_visible()
    nav = page.get_by_role("navigation", name="Message lists")
    nav.get_by_role("link", name="Pages without text").click()
    pages = [(keys[i], recording) for i in (14, 7)]
    assert listed(page, 2) == pages
    expect(page.get_by_role("group", name="Pager filters")).to_be_visible()
    expect(page.get_by_role("table").get_by_text("No text", exact=True)).to_have_count(2)
    page.get_by_role("link", name="Open in Search").click()
    expect(page.get_by_role("heading", name="Search", level=1)).to_be_visible()
    assert listed(page, 2) == pages
    page.go_back()
    nav.get_by_role("link", name="Batch checks").click()
    assert listed(page, 1) == [(keys[8], recording)]
    expect(page.get_by_role("table").get_by_text("Check passed", exact=True)).to_be_visible()
    page.get_by_role("link", name="Open in Search").click()
    expect(page.get_by_role("heading", name="Search", level=1)).to_be_visible()
    assert listed(page, 1) == [(keys[8], recording)]


def browse_filters(page: Page, viewer: Viewer, recording: str, keys: dict[int, str]) -> None:
    for tab, table_name, protocol, offset, column in (
        ("messages", "Messages", "pocsag", 6, "Text"),
        ("pages", "Pages without text", "pocsag", 7, "Recipient"),
        ("batches", "Batch checks", "pocsag-512-batch", 8, "Check"),
        ("reports", "Protocol reports", "lora", 17, "Report"),
    ):
        visit(page, viewer, f"#/messages?recording={recording}&tab={tab}")
        nav = page.get_by_role("navigation", name="Message lists")
        expect(nav.get_by_role("link", name="Text messages", exact=True)).to_be_visible()
        expect(nav.get_by_role("link", name="Messages", exact=True)).to_have_count(0)
        tuned = "150000207" if offset == 6 else "150000000"
        apply(page, **{
            "Words": f"type:{protocol}", "Protocol": protocol, "Receiver": "EX-Receiver-4",
            "From (UTC)": f"2025-10-28T12:00:{offset:02}",
            "Before (UTC)": f"2025-10-28T12:00:{offset + 1:02}",
            "Low (Hz)": tuned, "High (Hz, inclusive)": tuned, "Check": "passed",
        })  # fmt: skip
        assert listed(page, 1) == [(keys[offset], recording)]
        table = page.get_by_role("table", name=table_name, exact=True)
        expect(table.get_by_role("columnheader", name=column, exact=True)).to_be_visible()
        expect(table.get_by_role("columnheader", name="Frequency", exact=True)).to_be_visible()
        freq = "150.000207 MHz" if offset == 6 else "150.000 MHz"
        expect(table.get_by_role("cell", name=freq, exact=True)).to_be_visible()
        expect(table.get_by_role("columnheader", name="Report", exact=True)).to_have_count(
            int(tab == "reports")
        )
    apply(page, Receiver="EX-Other-Receiver")
    assert listed(page, 0) == []

    visit(page, viewer, f"#/messages?recording={recording}")
    apply(page, **{"Time range": "1"})
    assert listed(page, 0) == []
    apply(page, **{"Time range": "all", "Sender or recipient": "EX-M04", "Identity role": "sender"})
    expected = [(keys[i], recording) for i in (10, 9)]
    assert listed(page, 2) == expected
    apply(page, **{"Identity role": "recipient"})
    assert listed(page, 0) == []


def group_recipients(page: Page, viewer: Viewer, recording: str, keys: dict[int, str]) -> None:
    # Split the handset pair with other recipients so a heading alone cannot pass the check.
    viewer.pg.execute("UPDATE event SET t=t-interval '5.5 seconds' WHERE event_key=%s", (keys[9],))
    visit(page, viewer, f"#/messages?recording={recording}")
    original = listed(page, 8)
    assert original.index((keys[9], recording)) > original.index((keys[6], recording))
    table = page.get_by_role("table", name="Messages", exact=True)
    toggle = page.get_by_role("checkbox", name="Group by recipient")
    toggle.check()
    heading = table.get_by_role("rowheader", name="Recipient: EX-M05", exact=True)
    expect(heading).to_be_visible()
    following = heading.locator("xpath=../following-sibling::tr")
    assert [following.nth(i).get_attribute("data-key") for i in range(2)] == [keys[10], keys[9]]
    grouped = listed(page, 8)
    assert set(grouped) == set(original)
    assert grouped.index((keys[9], recording)) < grouped.index((keys[6], recording))
    toggle.uncheck()
    expect(heading).to_have_count(0)
    assert listed(page, 8) == original

    # Restore the timestamp used by the word and identity index before filtering.
    viewer.pg.execute("UPDATE event SET t=t+interval '5.5 seconds' WHERE event_key=%s", (keys[9],))
    visit(page, viewer, f"#/messages?recording={recording}")
    original = listed(page, 8)
    table.locator(f"tr[data-key='{keys[9]}']").get_by_role(
        "link", name="Filter by recipient EX-M05"
    ).click()
    assert listed(page, 2) == [(keys[i], recording) for i in (10, 9)]
    expect(page.get_by_label("Identity role", exact=True)).to_have_value("recipient")
    page.get_by_role("button", name=re.compile(r"^Remove the filter .*EX-M05$")).click()
    assert listed(page, 8) == original
    expect(page.get_by_label("Identity role", exact=True)).to_have_value("")


def detail_and_links(page: Page, viewer: Viewer, recording: str, keys: dict[int, str]) -> None:
    key = keys[1]
    visit(page, viewer, f"#/messages?recording={recording}&check=failed")
    assert listed(page, 1) == [(key, recording)]
    row = page.locator(f"#view tr[data-key='{key}']")
    row.get_by_role("button").click()
    row.get_by_role("link", name="View signal").click()
    screen, _, params = urlsplit(page.url).fragment.partition("?")
    assert screen == "/workbench" and parse_qs(params) == {"recording": [recording], "key": [key]}
    expect(page.get_by_role("heading", name="Signal workbench", level=1)).to_be_visible()
    page.go_back()
    panel = page.get_by_role("complementary", name="Details")
    panel.get_by_role("button", name=re.compile(r"150\.0002 MHz.*Note")).click()
    expect(panel.get_by_text(messages.NOTE, exact=True)).to_be_visible()
    assert f"rec={recording}" in page.url and f"item={key}" not in page.url
    assert listed(page, 1) == [(key, recording)]
    panel.get_by_role("button", name=re.compile(r"^150\.000 MHz")).click()
    correction = panel.get_by_role("table").filter(has_text=messages.CORRECTED)
    expect(correction.get_by_text(messages.ORIGINAL, exact=True)).to_be_visible()
    expect(correction.get_by_text(messages.CORRECTED, exact=True)).to_be_visible()
    activity = panel.get_by_role("link", name=re.compile("^All activity of EX-P01 on POCSAG pager"))
    # A failed address is evidence only. Open the same address on a checked page.
    expect(activity).to_have_count(0)
    page.goto(f"{viewer.url}#/messages?recording={recording}&item={keys[3]}&rec={recording}")
    activity.click()
    expect(page.get_by_role("heading", name="EX-P01", exact=True)).to_be_visible()
    assert parse_qs(urlsplit(page.url).fragment.partition("?")[2]) == {"id": ["pocsag::EX-P01"]}
    page.go_back()
    expect(activity).to_be_visible()
    page.go_back()  # leave the new screen and open message visible for both theme screenshots
    expect(correction.get_by_text(messages.CORRECTED, exact=True)).to_be_visible()


def check(page: Page, viewer: Viewer) -> None:
    with TemporaryDirectory() as folder:
        recording, keys = messages.load(viewer.pg, Path(folder))
        messages.load_reports(viewer.pg, Path(folder))
    viewer.pg.execute(
        "UPDATE event SET t=t+interval '0.123456 seconds',freq_hz=150000207 WHERE event_key=%s",
        (keys[6],),
    )
    prepare(viewer)
    messages.correct(viewer.pg, keys[1])
    failed_set(page, viewer)
    pager_scope(page, viewer, recording, keys)
    pager_filters(page, viewer, recording, keys)
    tuning(page, viewer, recording, keys)
    words(page, viewer, recording, keys)
    other_lists(page, viewer, recording, keys)
    browse_filters(page, viewer, recording, keys)
    group_recipients(page, viewer, recording, keys)
    detail_and_links(page, viewer, recording, keys)
    visit(page, viewer, f"#/messages?recording={recording}&field.speed=1200")
    viewer.tab_to(page, page.get_by_role("link", name="Protocol reports"))
    page.keyboard.press("Enter")
    assert listed(page, 6) == [(keys[i], recording) for i in (19, 18, 17, 16, 15, 13)]
    reports = page.get_by_role("table", name="Protocol reports")
    for part in (
        "Report: UI",
        "Frame: AVLC",
        "Label: EX",
        "Block: 3",
        "Spreading factor: 8",
        "Hop limit: 2",
        "Frame: 52 · Temperature (C): -4.5",
    ):
        expect(reports).to_contain_text(part)
    expect(page.get_by_role("group", name="Pager filters")).to_be_hidden()
    checked_reports(page, viewer)
    sorted_reports(page, viewer)


def sorted_reports(page: Page, viewer: Viewer) -> None:
    visit(page, viewer, "#/messages?tab=reports&type=sat-telemetry")
    expect(count(page)).to_have_text("61 items")
    expect(page.get_by_role("button", name="Show more")).to_be_visible()
    sort = page.get_by_label("Sort by", exact=True)
    with page.expect_response(
        lambda reply: urlsplit(reply.url).path == "/api/v1/messages"
    ) as first:
        sort.select_option("oldest")
    assert parse_qs(urlsplit(first.value.url).query).get("sort") == ["oldest"], (
        "Shared results did not send the Messages sort on page one"
    )
    expect(page.get_by_role("button", name="Show more")).to_be_visible()
    apply(page, Check="clear")
    expect(sort).to_have_value("oldest")
    expect(count(page)).to_have_text("59 items")
    with page.expect_response(
        lambda reply: (
            "after=" in urlsplit(reply.url).query and urlsplit(reply.url).path == "/api/v1/messages"
        )
    ) as following:
        page.get_by_role("button", name="Show more").click()
    assert parse_qs(urlsplit(following.value.url).query)["sort"] == ["oldest"]
    assert len(set(listed(page, 59))) == 59
    stamps = page.get_by_role("table", name="Protocol reports").locator("td:first-of-type time")
    seconds = sorted([*range(55), 57, 5, 20, 21])
    assert stamps.evaluate_all("nodes => nodes.map(n => n.dateTime)") == [
        f"2025-01-01T00:00:{second:02}.000000Z" for second in seconds
    ]


def checked_reports(page: Page, viewer: Viewer) -> None:
    visit(
        page,
        viewer,
        # Viewer ranges exclude their upper edge. Include the last whole hertz.
        "#/messages?tab=reports&type=sat-telemetry&freq=400000000..400012501"
        "&from=2025-01-01T00:00:01Z&to=2025-01-01T00:00:57Z",
    )
    table = page.get_by_role("table", name="Protocol reports")
    expect(count(page)).to_have_text("57 items")
    expect(table.get_by_text("Check failed", exact=True)).to_be_visible()
    expect(table.get_by_text("No check", exact=True)).to_be_visible()
    check = page.get_by_label("Check", exact=True)
    apply_ = page.get_by_role("button", name="Apply filters")
    for key, number in (("End", 55), ("Home", 57), ("End", 55)):
        viewer.tab_to(page, check)
        page.keyboard.press(key)
        viewer.tab_to(page, apply_)
        page.keyboard.press("Enter")
        expect(count(page)).to_have_text(f"{number} items")
    stamps = table.locator("tbody tr td:first-of-type time")
    expect(stamps).to_have_count(50)
    assert stamps.evaluate_all("nodes => nodes.map(n => n.dateTime)") == [
        f"2025-01-01T00:00:{i:02}.000000Z" for i in range(54, 4, -1)
    ]
    expect(table.get_by_text("Octets: 32", exact=True)).to_have_count(50)
    viewer.tab_to(page, page.get_by_role("button", name="Show more"), most=300)
    page.keyboard.press("Enter")
    until(page, "document.querySelectorAll('#view .pick input').length === 55")
    assert len(set(listed(page, 55))) == 55
    assert stamps.evaluate_all("nodes => nodes.slice(50).map(n => n.dateTime)") == [
        f"2025-01-01T00:00:0{i}.000000Z" for i in range(5, 0, -1)
    ]
    viewer.tab_to(page, page.get_by_role("link", name="Open in Search"), most=300)
    page.keyboard.press("Enter")
    expect(page.get_by_role("heading", name="Search", level=1)).to_be_visible()
    expect(count(page)).to_have_text("55 items")
    page.go_back()
    expect(check).to_have_value("clear")
    expect(count(page)).to_have_text("55 items")
    page.keyboard.press("Control+Home")


def keyboard(page: Page, viewer: Viewer) -> None:
    prepare(viewer)
    visit(page, viewer, PAGERS)
    settled(page)
    words_box = page.get_by_label("Words", exact=True)
    expect(words_box).to_be_visible()
    viewer.tab_to(page, words_box)
    page.keyboard.type("bring")
    check = page.get_by_label("Check", exact=True)
    viewer.tab_to(page, check)
    page.keyboard.press("End")
    page.keyboard.press("ArrowUp")
    apply_ = page.get_by_role("button", name="Apply filters")
    viewer.tab_to(page, apply_)
    page.keyboard.press("Enter")
    failed = listed(page, 15)
    search = page.get_by_role("link", name="Open in Search")
    viewer.tab_to(page, search)
    page.keyboard.press("Enter")
    expect(page.get_by_role("heading", name="Search", level=1)).to_be_visible()
    assert listed(page, 15) == failed
    page.go_back()
    toggle = page.get_by_role("checkbox", name="Group by recipient")
    viewer.tab_to(page, toggle)
    page.keyboard.press("Space")
    expect(toggle).to_be_checked()
    expect(page.get_by_role("table").get_by_role("rowheader").first).to_be_visible()
    row = page.get_by_role("table", name="Messages", exact=True).locator("[data-open]").first
    viewer.tab_to(page, row)
    page.keyboard.press("Enter")
    expect(
        page.get_by_role("complementary", name="Details").get_by_role("heading", level=2)
    ).not_to_have_text("Item")
