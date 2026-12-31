"""Compare checked messages during invented calls on both HTTP surfaces and in Calls."""

from pathlib import Path
from tempfile import TemporaryDirectory

from playwright.sync_api import Page, expect

from airsweeper import listen_feed, listen_store
from tests.test_web_conversation_message_match import MATCH, MATCH_MARKUP
from tests.test_web_conversations import _client
from tests.viewer import data
from tools.viewer.check_calls import load
from tools.viewer.check_search import prepare, settled, visit
from tools.viewer.run import Viewer

HZ = 453_000_000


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
    return made, other


def legacy(recordings: tuple[data.Recording, ...]) -> list[str]:
    with TemporaryDirectory() as folder:
        source, feed = Path(folder) / "source.db", Path(folder) / "feed.db"
        with listen_store.run(source, {}) as (db, run):
            for made in recordings:
                listen_store.insert(db, run, data.AUDIO, made.rows, made.source)
        listen_feed.publish(source, feed, Path(folder))
        with _client(Path(folder), conversation_database=feed.name) as client:
            [one] = client.get("/api/conversations?words=tailmarker").json()["items"]
            assert MATCH_MARKUP in one["message_match"]["text"]
            assert not client.get("/api/conversations?words=unrelated").json()["items"]
            return [row["text"] for row in one["messages"]]


def compare(page: Page, viewer: Viewer, *, keys: bool) -> None:
    recordings = scene()
    old = legacy(recordings)
    assert old == [f"example {n}" for n in range(100)]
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
    assert [m["text"] for m in panel["messages"]] == old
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


def check(page: Page, viewer: Viewer) -> None:
    compare(page, viewer, keys=False)


def keyboard(page: Page, viewer: Viewer) -> None:
    compare(page, viewer, keys=True)
