"""Follow every bar from two invented summer evenings to the real Search page."""

from __future__ import annotations

import csv
import re
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import Page, expect

from tests.viewer.data import Recording
from tools.viewer.check_calls import load
from tools.viewer.check_search import prepare, settled, visit
from tools.viewer.run import Viewer


def begin(page: Page, viewer: Viewer, *, single: bool) -> None:
    captures = []
    for day, n in ((5, 22), (6, 16)):
        capture = Recording(
            f"summer-{day}",
            "EX-A",
            datetime(2026, 6, day, 17, tzinfo=UTC),
            150_000_000,
            minutes=120 if day == 5 else 90,
        )
        for i in range(n):
            capture.add("calls", "dmr", 3600 + i * 60, source="EX-1", seconds=4, status="ok")
        if day == 5:
            capture.add("calls", "dmr", 3700, channel=-1, source="EX-1", seconds=4, status="ok")
        capture.heard("dmr", 3701, decoded={"text": "another kind"})
        captures.append(capture)
    outside = Recording(
        "later-out-of-scope", "EX-B", datetime(2026, 6, 20, 10, tzinfo=UTC), 180_000_000
    )
    outside.heard("dmr", 10, decoded={"text": "outside the band"})
    load(viewer, *captures, outside)
    if single:
        viewer.pg.execute("UPDATE recording SET radio='EX-A'")
    prepare(viewer)
    visit(
        page,
        viewer,
        "#/analysis?freq=150000000..151000000&receiver=EX-A&q=kind:call&type=dmr&encrypted=no",
    )
    expect(page.locator("a.activity")).to_have_count(8)
    for i, n in enumerate((22, 16)):
        hour = (
            page.locator(".period")
            .nth(i)
            .get_by_role("table", name="Hour")
            .get_by_role("link", name="19:00 BST")
        )
        expect(hour).to_have_text(str(n))
    expect(page.get_by_label("From", exact=True).first).to_have_value("2026-06-05T18:00")
    expect(page.get_by_label("From", exact=True).last).to_have_value("2026-06-06T18:00")
    if single:
        expect(page.get_by_role("combobox", name="Receiver", exact=True).first).to_be_disabled()
        expect(page.locator(".periods")).to_contain_text("Only one receiver")


def clock_change(page: Page, viewer: Viewer) -> None:
    # One capture straddles the two local 01:00 hours. Check each link against
    # independent UTC bounds, not the range that the link itself supplied.
    visit(
        page,
        viewer,
        "#/analysis?from=2025-10-25T22:00Z&to=2025-10-26T02:00Z&check=failed&type=pocsag&snr=10..&receiver=EX-Receiver-1",
    )
    table = page.locator(".period").first.get_by_role("table", name="Hour")
    for i, suffix in enumerate(("BST", "GMT")):
        bar = table.get_by_role("link", name=f"01:00 {suffix}")
        with page.expect_response(lambda r: urlsplit(r.url).path == "/api/v1/search") as reply:
            bar.click()
        settled(page)
        data = reply.value.json()
        expected = viewer.pg.execute(
            """SELECT e.event_key,r.uid FROM event e JOIN recording r ON r.id=e.recording_id
            JOIN protocol p ON p.id=e.protocol_id WHERE p.name='pocsag' AND e.checked='failed' AND e.snr_db>=10
            AND r.radio='EX-Receiver-1' AND e.t>=%s AND e.t<%s ORDER BY e.t DESC""",
            (datetime(2025, 10, 26, i, tzinfo=UTC), datetime(2025, 10, 26, i + 1, tzinfo=UTC)),
        )
        assert data["items"] and [(r["key"], r["recording"]) for r in data["items"]] == [
            (key, rec.hex) for key, rec in expected
        ]
        page.go_back()
        expect(bar).to_have_text(str(len(data["items"])))


def edit_folded_range(page: Page, viewer: Viewer) -> None:
    visit(page, viewer, "#/analysis?from=2025-10-26T00:30Z&to=2025-10-26T01:30Z")
    first = page.get_by_role("group", name="First", exact=True)
    start, end = first.get_by_label("From"), first.get_by_label("Before")
    compare = page.get_by_role("button", name="Compare", exact=True)
    expect(start).to_have_value("2025-10-26T01:30")
    expect(end).to_have_value("2025-10-26T01:30")
    # Untouched fields stand for two different UTC instants in the clock fold.
    compare.click()
    expect(page).to_have_url(re.compile(r"independent=true"))
    expect(page.get_by_role("table", name="First: Hour")).to_be_visible()
    params = parse_qs(urlsplit(page.url).fragment.split("?")[1])
    assert params["from"] == ["2025-10-26T00:30Z"] and params["to"] == ["2025-10-26T01:30Z"]
    end.fill(start.input_value())
    compare.click()
    expect(end, "edited equal analysis times must be marked invalid").to_have_attribute(
        "aria-invalid", "true"
    )
    expect(start).to_have_attribute("aria-invalid", "true")
    expect(end).to_be_focused()
    end.fill("2025-10-26T01:40")
    expect(first.locator('[aria-invalid="true"]')).to_have_count(0)
    compare.click()
    expect(page).to_have_url(re.compile(r"to=2025-10-26T01%3A40%3A00.000Z"))


def gap_targets(page: Page) -> None:
    for day, period in enumerate(page.locator(".period").all(), start=5):
        links = period.get_by_role("list").get_by_role("link")
        expect(links).to_have_count(5)
        for minute, link in enumerate(links.all()):
            box = link.bounding_box()
            assert box and min(box["width"], box["height"]) >= 24, f"Undersized gap link: {box}"
            # Each range includes both calls, with an exclusive upper bound.
            start = datetime(2026, 6, day, 18, minute, tzinfo=UTC)
            params = parse_qs(urlsplit(link.get_attribute("href") or "").fragment.split("?")[1])
            assert datetime.fromisoformat(params["from"][0]) == start
            assert datetime.fromisoformat(params["to"][0]) == start + timedelta(
                minutes=1, microseconds=1
            )


def busy_evening(page: Page, viewer: Viewer) -> None:
    # The first evening is too busy to compare. The other still has one
    # message, and its link must open only that evening.
    viewer.pg.execute("""INSERT INTO event(t,freq_hz,uid,event_key_bytes,recording_id,decoder_id,protocol_id,kind,checked)
        SELECT t,freq_hz,md5(i::text)::uuid,decode(repeat(md5(i::text),2),'hex'),recording_id,decoder_id,protocol_id,kind,checked
        FROM (SELECT e.* FROM event e JOIN recording r ON r.id=e.recording_id
            WHERE r.radio='EX-A' AND e.t>='2026-06-05T17:00Z' AND e.t<'2026-06-05T23:00Z'
            AND e.kind='message' LIMIT 1) seed CROSS JOIN generate_series(1,26000) i""")
    visit(page, viewer, "#/analysis?receiver=EX-A&kind=message")
    result = page.get_by_role("table", name="Second: Hour").get_by_role("link", name="19:00 BST")
    expect(result).to_have_text("1")
    expect(page.get_by_role("table", name="First: Hour")).to_have_count(0)
    expect(page.get_by_role("status").filter(has_text="First")).to_be_visible()
    with page.expect_response(lambda r: urlsplit(r.url).path == "/api/v1/search") as reply:
        result.click()
    settled(page)
    [message] = reply.value.json()["items"]
    assert message["t"].startswith("2026-06-06T18:")


def aligned_comparison(page: Page, viewer: Viewer) -> None:
    visit(page, viewer, "#/analysis?freq=149000000..151000000&receiver=EX-A&q=kind:call")
    table = page.get_by_role("table", name="Channel comparison")
    by_rate = table.get_by_role("button", name="Period 1 rate")
    main = table.get_by_role("row").filter(
        has=page.get_by_role("rowheader", name="150.000 MHz", exact=True)
    )
    expect(main.get_by_role("cell", name="11", exact=True)).to_be_visible()
    expect(main.get_by_role("cell", name="10.67", exact=True)).to_be_visible()
    by_rate.click()
    expect(table.get_by_role("row").nth(1)).to_contain_text("150.000 MHz")
    by_rate.click()
    quiet = table.get_by_role("row").nth(1)
    expect(quiet.get_by_role("cell", name="-100%", exact=True)).to_be_visible()
    with page.expect_download() as download:
        page.get_by_role("button", name="Download comparison CSV").click()
    with download.value.path().open(newline="") as exported:
        _, first, second = list(csv.DictReader(exported))
    assert first["channel_hz"] == "149987500" and float(first["change_percent"]) == -100
    assert (
        second["channel_hz"] == "150000000"
        and float(second["period_2_transmissions_per_hour"]) == 16 / 1.5
    )
    with page.expect_response(lambda r: urlsplit(r.url).path == "/api/v1/search") as response:
        quiet.get_by_role("link", name="0", exact=True).click()
    settled(page)
    data = response.value.json()
    assert not data["items"]
    assert data["filter"]["frequencies"] == [{"hz": 149987500, "tolerance": 0}]
    assert data["filter"]["from"].startswith("2026-06-06T17:")
    page.go_back()
    query = page.get_by_label("Search both periods", exact=True)
    query.fill("kin")
    expect(page.locator("#analysis-query-suggestions > option").first).to_have_attribute(
        "value", "kind:"
    )


def correct_invalid_query(page: Page, viewer: Viewer) -> None:
    viewer.expected.add("400 for /api/v1/analysis/choices")
    with page.expect_response(
        lambda reply: urlsplit(reply.url).path == "/api/v1/analysis/choices" and reply.status == 400
    ):
        visit(page, viewer, "#/analysis?receiver=EX-A&freq=150000000..151000000&q=kind:cal")
    query = page.get_by_label("Search both periods", exact=True)
    expect(query, "invalid analysis query must stay editable").to_be_editable()
    expect(query).to_have_value("kind:cal")
    expect(page.locator("form").filter(has=query).get_by_role("alert")).to_be_visible()
    expect(page.get_by_label("From", exact=True).last).to_have_value("2026-06-06T18:00")
    query.fill("kind:call")
    page.get_by_role("button", name="Compare", exact=True).click()
    hour = page.get_by_role("table", name="Second: Hour").get_by_role("link", name="19:00 BST")
    expect(hour).to_have_text("16")


def check(page: Page, viewer: Viewer) -> None:
    begin(page, viewer, single=False)
    original = page.url
    clock_change(page, viewer)
    edit_folded_range(page, viewer)
    page.goto(original)
    expect(page.locator("a.activity")).to_have_count(8)
    page.get_by_label("From", exact=True).first.fill("2026-06-05T18:45")
    page.get_by_role("button", name="First evening").click()
    expect(page.get_by_label("From", exact=True).first).to_have_value("2026-06-05T18:00")
    page.get_by_role("button", name="Compare", exact=True).click()
    links = page.locator(".period a")
    expect(links).to_have_count(20)
    gap_targets(page)
    for i in range(links.count()):
        anchor = links.nth(i)
        with page.expect_response(lambda r: urlsplit(r.url).path == "/api/v1/search") as reply:
            anchor.click()
        settled(page)
        data = reply.value.json()
        filters = data["filter"]
        assert filters["receivers"] == ["EX-A"] and filters["types"] == ["dmr"]
        assert filters["kinds"] == ["call"] and filters["encrypted"] is False
        assert filters["frequencies"] in (
            [{"low": 150000000, "high": 151000000}],
            [{"hz": 150000000, "tolerance": 0}],
        )
        params = parse_qs(urlsplit(page.url).fragment.split("?")[1])
        assert filters["from"] == params["from"][0] and filters["to"] == params["to"][0]
        assert filters["from"].startswith("2026-06-05" if i < 10 else "2026-06-06")
        expected = viewer.pg.execute(
            """SELECT e.event_key,r.uid FROM event e JOIN recording r ON r.id=e.recording_id
            WHERE e.kind='call' AND r.radio='EX-A' AND e.freq_hz=150000000 AND e.t>=%s AND e.t<%s ORDER BY e.t DESC""",
            (filters["from"], filters["to"]),
        )
        assert [(r["key"], r["recording"]) for r in data["items"]] == [
            (key, rec.hex) for key, rec in expected
        ]
        n = 22 if i < 10 else 16
        assert len(data["items"]) == [n, 0, n, n, n, 2, 2, 2, 2, 2][i % 10]
        page.go_back()
        expect(anchor).to_be_visible()
    page.keyboard.press("Home")
    expect(page.get_by_role("heading", level=1)).to_be_in_viewport(ratio=1)
    aligned_comparison(page, viewer)
    correct_invalid_query(page, viewer)
    busy_evening(page, viewer)


def keyboard(page: Page, viewer: Viewer) -> None:
    begin(page, viewer, single=True)
    for name in ("First evening", "Second evening", "Compare"):
        viewer.tab_to(page, page.get_by_role("button", name=name, exact=True))
        page.keyboard.press("Enter")
    bar = (
        page.locator(".period")
        .nth(1)
        .get_by_role("table", name="Hour")
        .get_by_role("link", name="19:00 BST")
    )
    bar.wait_for()
    viewer.tab_to(page, bar)
    page.keyboard.press("Enter")
    settled(page)
    expect(page.locator("#view .rows [data-key]")).to_have_count(16)
    page.go_back()
    expect(bar).to_be_focused()
    gap_targets(page)
    gap = page.locator(".period").nth(1).get_by_role("list").get_by_role("link").nth(2)
    viewer.tab_to(page, gap)
    destination = gap.evaluate("a => a.href")
    page.keyboard.press("Enter")
    settled(page)
    expect(page).to_have_url(destination)
    expect(page.locator("#view .rows [data-key]")).to_have_count(2)
    page.go_back()
    expect(gap).to_be_focused()
    page.keyboard.press("Home")
    expect(page.get_by_role("heading", level=1)).to_be_in_viewport(ratio=1)
