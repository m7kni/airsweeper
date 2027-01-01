"""Find checked messages in Calls through the viewer API and browser."""

from playwright.sync_api import Page, expect

from tests.viewer import data
from tools.viewer.check_calls import load
from tools.viewer.check_search import prepare, settled, visit
from tools.viewer.run import Viewer

HZ = 453_000_000
PAGING_CHANNEL = 3
PAGING_HZ = HZ + PAGING_CHANNEL * 12_500
MATCH_MARKUP = "<i>tailmarker filterprobe</i>"
MATCH = f"{'prefix ' * 80}{MATCH_MARKUP}{' suffix' * 80}"


def scene() -> tuple[data.Recording, data.Recording]:
    made, other = (
        data.Recording(name, "EX-Example", data.CLOCK_CHANGE, HZ) for name in ("during", "away")
    )
    made.add("calls", "dmr", 10, seconds=4, slot=1, status="audio")
    for n in range(100):
        made.heard("dmr", 10 + n / 100, decoded={"text": f"example {n}"})
    made.heard("dmr", 14, decoded={"text": MATCH, "slot": 1})
    made.heard("dmr", 14.01, decoded={"text": "unrelated time"})
    made.heard("dmr", 11, channel=1, decoded={"text": "unrelated channel"})
    made.heard("dmr", 12, decoded={"text": "unrelated slot", "slot": 2})
    made.heard("dmr", 13, passed=False, decoded={"text": "unrelated check"})
    other.heard("dmr", 11, decoded={"text": "unrelated recording"})
    # Three pages, with short standalone links on a separate channel.
    for n in range(103):
        start = 120 + n * 30
        made.add("calls", "dmr", start, PAGING_CHANNEL, seconds=4, slot=1, status="audio")
        made.heard("dmr", start + 1, channel=PAGING_CHANNEL, decoded={"text": f"paging {n:03}"})
    return made, other


def paging(page: Page, viewer: Viewer, *, keys: bool) -> None:
    for width, height in ((1280, 800), (320, 640)):
        page.set_viewport_size({"width": width, "height": height})
        visit(page, viewer, f"#/calls?freq={PAGING_HZ}")
        settled(page)
        toggle = page.get_by_text("Search transcripts and checked messages", exact=True)
        if keys:
            viewer.tab_to(page, toggle)
            page.keyboard.press("Enter")
        else:
            toggle.click()
        search = page.locator("details").filter(has=toggle)
        box = search.get_by_role("searchbox", name="Words during calls")
        if keys:
            viewer.tab_to(page, box)
        box.fill("paging")
        page.keyboard.press("Enter")
        results = search.locator('[aria-live="polite"]')
        links = results.get_by_role("link")
        forward = results.get_by_role("button", name="Next matches")
        back = results.get_by_role("button", name="Previous matches")
        expect(links.first).to_contain_text("paging 102")
        expect(links).to_have_count(50)
        smallest = links.evaluate_all("""links => {
            const boxes = links.map(link => link.getBoundingClientRect());
            return [Math.min(...boxes.map(b => b.width)), Math.min(...boxes.map(b => b.height))];
        }""")
        viewer.tab_to(page, forward)
        # Hold the real read so the test observes focus while the pager is absent.
        with viewer.pg.transaction():
            viewer.pg.execute("SET LOCAL lock_timeout='3s'")
            viewer.pg.execute("LOCK TABLE radio.event IN ACCESS EXCLUSIVE MODE")
            page.keyboard.press("Enter")
            expect(results).to_have_text("Searching…")
            pending_focus = results.evaluate("node => node.contains(document.activeElement)")
        expect(links.first).to_contain_text("paging 052")
        assert pending_focus and min(smallest) >= 24, (
            f"Calls match paging must retain focus and 24 px targets at {width}px: "
            f"focus retained while loading={pending_focus}, smallest target={smallest}"
        )
        expect(forward).to_be_focused()
        for first, focused in (("002", back), ("052", back), ("102", forward)):
            page.keyboard.press("Enter")
            expect(links.first).to_contain_text(f"paging {first}")
            expect(focused).to_be_focused()
        # If the user leaves the results while loading, the reply must not pull them back.
        find = search.get_by_role("button", name="Find conversations")
        with viewer.pg.transaction():
            viewer.pg.execute("SET LOCAL lock_timeout='3s'")
            viewer.pg.execute("LOCK TABLE radio.event IN ACCESS EXCLUSIVE MODE")
            page.keyboard.press("Enter")
            expect(results).to_have_text("Searching…")
            page.keyboard.press("Shift+Tab")
            expect(find).to_be_focused()
        expect(links.first).to_contain_text("paging 052")
        expect(find).to_be_focused()


def compare(page: Page, viewer: Viewer, *, keys: bool) -> None:
    recordings = scene()
    made = recordings[0]
    for n, fields in enumerate(
        ({"protected": True}, {"payload_state": "encrypted"}, {"file": "example.txt"})
    ):
        made.heard("dmr", 11.1 + n / 10, decoded={"text": "blocked example.txt", **fields})
    made.heard("dmr", 12.5, decoded={"text": "blocked cipher"})
    made.add("calls", "dmr", 30, seconds=4, slot=1, status="encrypted-skip", encrypted=True)
    made.heard("dmr", 31, decoded={"text": "blocked call"})
    made.add("calls", "dmr", 60, seconds=4, slot=1, status="audio", channel=2)
    made.heard("dmr", 61, channel=2, decoded={"text": "example later"})
    load(viewer, *recordings)
    # Keep a document on an encrypted event, as a stale load might.
    viewer.pg.execute("""UPDATE event SET encrypted=true WHERE id IN
        (SELECT event_id FROM document WHERE text='blocked cipher')""")
    viewer.pg.execute("""INSERT INTO document(event_id,part,t,freq_hz,text,text_hash)
        SELECT id,'transcript',t,freq_hz,'spoken example',uid FROM event
        WHERE kind='call' AND freq_hz=453000000 AND NOT encrypted""")
    prepare(viewer)
    visit(page, viewer, f"#/calls?freq={HZ}")
    settled(page)
    api = viewer.url + "api/v1/"
    search = api + "calls/conversations"
    assert not page.request.get(search, params={"q": "tailmarker"}).json()["items"]
    reply = page.request.get(search, params={"during": "TAILMARKER"}).json()
    assert reply.get("during") == "TAILMARKER", "Joined search did not run"
    [hit] = reply["items"]
    assert MATCH_MARKUP in hit["text"] and len(hit["text"]) < len(MATCH)
    [spoken] = page.request.get(search, params={"during": "spoken example"}).json()["items"]
    assert spoken["key"] == hit["key"] and spoken["kind"] == "transcript"
    asked = {"during": "example", "limit": 1}
    first = page.request.get(search, params=asked).json()
    assert first["items"][0]["text"] == "example later"
    second = page.request.get(search, params=asked | {"offset": first["next"]}).json()
    assert second["items"][0]["key"] == hit["key"] and second["next"] is None
    assert not page.request.get(
        search, params={"during": "tailmarker", "filter": '{"frequencies":[{"hz":454000000}]}'}
    ).json()["items"]
    for term in ("unrelated", "blocked"):
        assert not page.request.get(search, params={"during": term}).json()["items"]
    detail = api + f"items/{hit['key']}/conversation"
    assert "messages" not in page.request.get(detail).json()
    panel = page.request.get(detail, params={"messages": "1", "during": "tailmarker"}).json()
    assert [m["text"] for m in panel["messages"]] == [f"example {n}" for n in range(100)]
    assert panel["more_messages"] and MATCH_MARKUP in panel["message_match"]["text"]
    toggle = page.get_by_text("Search transcripts and checked messages", exact=True)
    toggle.press("Enter") if keys else toggle.click()
    box = page.get_by_role("searchbox", name="Words during calls")
    box.fill("tailmarker")
    box.press("Enter")
    hit_link = page.get_by_role("link").filter(has_text=MATCH_MARKUP)
    hit_link.press("Enter") if keys else hit_link.click()
    notes = page.get_by_role("region", name="Checked messages during calls")
    expect(notes).to_contain_text("example 0")
    expect(notes).to_contain_text(MATCH_MARKUP)
    expect(notes.locator("i")).to_have_count(0)
    expect(notes).not_to_contain_text("blocked")
    paging(page, viewer, keys=keys)


def check(page: Page, viewer: Viewer) -> None:
    compare(page, viewer, keys=False)


def keyboard(page: Page, viewer: Viewer) -> None:
    compare(page, viewer, keys=True)
