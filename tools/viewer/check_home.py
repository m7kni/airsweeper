"""Drive the Home briefing against the invented evening in the real viewer."""

import json
from datetime import UTC, datetime
from itertools import pairwise
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import Locator, Page, expect
from psycopg.types.json import Jsonb

from airsweeper.harvest import evidence
from airsweeper.viewer.edits import suggestions
from tests.viewer.data import servers
from tests.viewer.data.suggestions import candidate, targets
from tools.viewer.check_edits import activate
from tools.viewer.check_search import prepare
from tools.viewer.run import Viewer

HOME = "#/home?night=2025-10-25"


def axes(page: Page) -> None:
    chart = page.get_by_role("figure", name="Records in each hour")
    expect(chart).to_be_visible()
    for width in (1440, 375):
        page.set_viewport_size({"width": width, "height": 900})
        measured = chart.evaluate("""chart => {
            const box = name => chart.querySelector(name).getBoundingClientRect();
            const text = name => {
                const range = document.createRange();
                range.selectNodeContents(chart.querySelector(name));
                return range.getBoundingClientRect();
            };
            const x = box('.xax'), plot = box('.plot');
            const zero = text('.yax span:last-child'), first = text('.xax span:first-child');
            return {
                offset: x.left - plot.left, rightOffset: x.right - plot.right,
                overlap: zero.right > first.left && zero.bottom > first.top && first.bottom > zero.top,
            };
        }""")
        assert (
            abs(measured["offset"]) <= 1
            and abs(measured["rightOffset"]) <= 1
            and not measured["overlap"]
        ), f"Column X-axis must sit under the plot without overlapping zero: {width}px {measured}"


def _fixtures(viewer: Viewer) -> None:
    pg = viewer.pg
    pg.execute("""CREATE TABLE harvest_source(source text PRIMARY KEY,
        recording_id int UNIQUE NOT NULL REFERENCES recording ON DELETE CASCADE,digest text NOT NULL)""")
    evidence.migrate(pg)
    for (recording,) in pg.execute("SELECT id FROM recording").fetchall():
        evidence._summarise(pg, recording)
    # A wide Y-axis label exposes an offset hidden by the small counts in the demo.
    assert pg.execute("UPDATE recording_activity SET events=12000 WHERE kind='call'").rowcount > 0
    assert (
        pg.execute("UPDATE recording_activity SET events=5000000 WHERE kind='signal'").rowcount > 0
    )
    assert (
        pg.execute("""INSERT INTO burst_activity(recording_id,hour,freq_hz,bursts,empty,seconds)
        SELECT id,start,centre_hz,17,3,0 FROM recording WHERE start='2025-10-26T03:00Z'""").rowcount
        == 1
    )
    pg.execute(f"GRANT SELECT ON ALL TABLES IN SCHEMA radio TO {servers.READER}")
    prepare(viewer)
    _load_suggestions(viewer)


def _load_suggestions(viewer: Viewer, *, extra: int = 0) -> None:
    rows = targets()
    rows[1]["candidates"].extend(candidate(f"EX Proposal {i}") for i in range(extra))
    with TemporaryDirectory() as folder:
        source = Path(folder) / "invented.json"
        source.write_text(json.dumps({"version": 1, "suggestions": rows}))
        source.chmod(0o600)
        suggestions.load(viewer.pg.info.dsn, source)


def _card(page: Page, title: str) -> Locator:
    return page.locator("section").filter(has=page.get_by_role("heading", name=title, exact=True))


def _suggestion_count(queue: Locator, spoken: str, visible: str) -> None:
    names = queue.get_by_role("link", name=f"Open name suggestions: {spoken}", exact=True)
    expect(names, "Home must count open proposals, not subjects").to_be_visible()
    expect(names.get_by_text(visible, exact=True)).to_be_visible()
    expect(names).to_have_attribute("href", "#/tags?tab=names")


def _query(anchor: Locator) -> dict[str, list[str]]:
    href = anchor.get_attribute("href")
    assert href
    return parse_qs(urlsplit(urlsplit(href).fragment).query)


def _top(locator: Locator) -> float:
    return locator.evaluate("node => node.getBoundingClientRect().top")


def exercise(page: Page, viewer: Viewer, *, keys: bool) -> None:
    _fixtures(viewer)
    page.clock.set_fixed_time(datetime(2025, 10, 26, 12, 30, tzinfo=UTC))
    page.goto(viewer.url + HOME)
    axes(page)

    counts = page.get_by_role("region", name="Counts")
    chart = page.get_by_role("figure", name="Records in each hour")
    picker = page.get_by_role("group", name="Chart series")
    queue = _card(page, "Action queue")
    first = _card(page, "Heard for the first time")
    protocols = _card(page, "Top protocols")
    status = _card(page, "System status")
    tops = [_top(node) for node in (counts, chart, queue, first, protocols, status)]
    assert all(a < b for a, b in pairwise(tops)), (
        "The briefing should lead with counts and the chart, not reachability"
    )
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), (
        "The Home briefing should not scroll sideways on mobile"
    )

    press = activate(page, viewer, keys, most=200)
    voice = picker.get_by_role("button", name="Calls & Messages")
    unknown = picker.get_by_role("button", name="Unknown signals")
    both = picker.get_by_role("button", name="All", exact=True)
    voice_links = chart.get_by_role("link").and_(chart.locator("[href*='kind=call']"))
    unknown_links = chart.get_by_role("link").and_(chart.locator("[href*='kind=signal']"))
    expect(voice).to_have_attribute("aria-pressed", "true")
    expect(voice_links.first).to_be_visible()
    expect(unknown_links).to_have_count(0)
    assert _query(voice_links.first)["kind"] == ["call", "message"]
    heard_scale = chart.locator(".yax span").first.inner_text()
    press(unknown)
    expect(unknown).to_have_attribute("aria-pressed", "true")
    expect(voice_links).to_have_count(0)
    expect(unknown_links.first).to_be_visible()
    assert _query(unknown_links.first)["kind"] == ["signal"]
    noise_scale = chart.locator(".yax span").first.inner_text()
    assert int(noise_scale.replace(",", "")) > 10 * int(heard_scale.replace(",", ""))
    press(both)
    expect(voice_links.first).to_be_visible()
    expect(unknown_links.first).to_be_visible()
    expect(chart.locator(".yax span").first).to_have_text(noise_scale)

    expect(protocols.get_by_role("link", name="DMR", exact=True)).to_be_visible()
    expect(status.get_by_text("Faint bursts", exact=True).locator("+ dd")).to_have_text("17")
    expect(status.get_by_text("Energy-only windows", exact=True).locator("+ dd")).to_have_text("3")
    open_following = queue.get_by_role("link", name="Open Following", exact=True)
    expect(open_following).to_be_visible()
    expect(open_following).to_have_attribute("href", "#/following")
    more = queue.get_by_text("Following and name suggestions", exact=True)
    press(more)
    # The fixture has three subjects, but one has two proposals, so four are open.
    _suggestion_count(queue, "4", "4")
    expect(queue.get_by_role("link", name="Unread following items: 0")).to_be_visible()
    press(queue.get_by_text("Find something to follow"))
    quick = queue.get_by_role("link", name="DMR talkgroup EX-TG7")
    expect(quick).to_be_visible()
    assert _query(quick) == {"id": ["dmr-group::EX-TG7"], "role": ["group"]}
    press(first.get_by_role("link", name="View all first heard"))
    expect(first.get_by_role("link", name="Show the latest five")).to_be_visible()
    assert first.get_by_role("listitem").count() > 5

    windows = page.get_by_role("navigation", name="Home time window")
    for label, start in (
        ("Today", "2025-10-25T23:00:00.000Z"),  # midnight in London before the clocks go back
        ("Last 24 hours", "2025-10-25T13:00:00.000Z"),
        ("Last 7 days", "2025-10-19T13:00:00.000Z"),
        ("Last night", "2025-10-25T17:00:00.000Z"),
    ):
        choice = windows.get_by_role("link", name=label, exact=True)
        press(choice)
        expect(choice).to_have_attribute("aria-current", "page")
        tile = counts.get_by_role("link", name="Calls")
        expect(tile).to_be_visible()
        query = _query(tile)
        assert query["from"] == [start]
        assert query["to"] == [
            "2025-10-26T08:00:00.000Z" if label == "Last night" else "2025-10-26T13:00:00.000Z"
        ]
        expect(chart).to_be_visible()

    # The follow contains six calls, of which four were imported with times before the mark.
    viewer.pg.execute(
        """INSERT INTO viewer.follow(id,name,filters,marked,revision,alert_on,unread)
        VALUES(gen_random_uuid(),'Example group',%s,'2025-10-25T23:35Z',gen_random_uuid(),true,'{}')""",
        (Jsonb({"identities": [{"id": "dmr-group::EX-TG8"}], "kinds": ["call"]}),),
    )
    page.reload()
    expect(queue.get_by_role("link", name="Unread alerts: 1")).to_be_visible()
    press(more)
    expect(queue.get_by_role("link", name="Unread following items: 6")).to_be_visible()
    expect(queue.get_by_text("Find something to follow")).to_have_count(0)

    # Cross the overview cap with 10,001 open proposals, still on only three subjects.
    _load_suggestions(viewer, extra=9_997)
    page.reload()
    press(more)
    _suggestion_count(queue, "more than 10,000", "10,000+")
    page.set_viewport_size({"width": 1440, "height": 900})
    _suggestion_count(queue, "more than 10,000", "10,000+")


def check(page: Page, viewer: Viewer) -> None:
    exercise(page, viewer, keys=False)


def keyboard(page: Page, viewer: Viewer) -> None:
    exercise(page, viewer, keys=True)
