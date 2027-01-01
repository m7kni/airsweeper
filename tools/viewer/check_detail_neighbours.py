"""Step between real search results without changing the passage disclosure or Back history."""

from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import Page, expect

from tests.viewer.data.embeddings import MODEL
from tools.viewer import check_coverage
from tools.viewer.check_edits import activate
from tools.viewer.check_search import prepare, rows, settled, shown, visit
from tools.viewer.run import Viewer

EDITS = True
viewer_settings = check_coverage.viewer_settings


def query(href: str) -> dict[str, list[str]]:
    return parse_qs(urlsplit(href).fragment.partition("?")[2])


def exercise(page: Page, viewer: Viewer, keys: bool) -> None:
    prepare(viewer)
    viewer.pg.execute(
        """WITH model AS (
            INSERT INTO radio.embedding_model(name, dimensions) VALUES (%s, 1024) RETURNING id
        ), docs AS (
            SELECT %s AS body UNION SELECT min(d.text) FROM radio.document d
            WHERE d.text LIKE 'Please send the equipment to gate %%'
            UNION SELECT 'car'
        ) INSERT INTO radio.embedding(text_hash, model, vec)
        SELECT left(encode(sha256(convert_to(body,'UTF8')),'hex'),32)::uuid, model.id,
            (ARRAY[1]::real[] || array_fill(0::real,ARRAY[1023]))::halfvec FROM docs CROSS JOIN model""",
        (MODEL, check_coverage.TEXT),
    )
    visit(page, viewer, "#/search?q=car&mode=meaning&kind=message")
    page.evaluate("""async () => {
        const { send } = await import('/core/api.js');
        await send('POST', '/meaning/settings', { server: true, enabled: true, speech: false, allowed: ['pocsag'], daily: 50 });
    }""")
    page.reload()
    results = page.get_by_role("region", name="Results")
    groups = results.locator("details.passage")
    expect(groups).to_have_count(2)
    panel = page.locator("#panel")
    press = activate(page, viewer, keys)
    destinations = []
    for group in groups.all():
        summary = group.locator("summary")
        if keys:
            viewer.tab_to(page, summary)
            page.keyboard.press("Space")
        else:
            press(summary)
        assert group.evaluate("group => group.open")
        expect(panel).to_be_hidden()
        href = group.get_by_role("link").first.get_attribute("href")
        assert href
        destinations.append(query(href))
        if keys:
            page.keyboard.press("Space")
        else:
            press(summary)
        assert not group.evaluate("group => group.open")

    viewer.tab_to(page, groups.first.locator("summary"))
    history = page.evaluate("[history.length, history.state.id]")
    page.keyboard.press("Enter")
    expect(panel).to_be_visible()
    assert query(page.url) == destinations[0]
    next_item = panel.get_by_role("button", name="Next item")
    previous_item = panel.get_by_role("button", name="Previous item")
    press(next_item)
    assert query(page.url) == destinations[1], "Next item must open the next meaning result"
    expect(next_item).to_be_focused()
    assert not groups.nth(1).evaluate("group => group.open")
    press(previous_item)
    assert query(page.url) == destinations[0]
    expect(previous_item).to_be_focused()
    assert not groups.first.evaluate("group => group.open")
    assert page.evaluate("[history.length, history.state.id]") == history

    visit(page, viewer, "#/search?q=vehicle&kind=message&type=pocsag")
    settled(page)
    first, second, *_ = shown(page)
    press(rows(page).first)
    assert query(page.url)["item"] == [first]
    press(next_item)
    assert query(page.url)["item"] == [second]
    press(previous_item)
    assert query(page.url)["item"] == [first]


def check(page: Page, viewer: Viewer) -> None:
    exercise(page, viewer, False)


def keyboard(page: Page, viewer: Viewer) -> None:
    exercise(page, viewer, True)
