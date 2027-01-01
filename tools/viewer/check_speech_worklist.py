"""Review invented speech work from the real Coverage, Operations and Calls pages."""

import json
from urllib.parse import parse_qs, urlencode, urlsplit

from playwright.sync_api import Locator, Page, expect

from airsweeper.listen import transcript_queue
from tests.viewer import data
from tests.viewer.data import calls
from tools.viewer.check_calls import card, keys, load
from tools.viewer.check_player import tone
from tools.viewer.check_search import count, prepare, settled, shown, visit
from tools.viewer.run import Viewer

EDITS = True
SOUND = True
AIR, GENERAL = "atc-whisper", "cohere-transcribe-2"
BASE = "/api/v1/calls/conversations"


def fixture(viewer: Viewer) -> dict[str, str]:
    made = data.Recording("speech-example", "EX-Receiver-1", calls.DAY, calls.CHANNEL)
    air = data.Recording("speech-air-example", "EX-Receiver-1", calls.DAY, 125_000_000)
    for i in range(52):
        # No other recordings in the fixture have airband calls.
        air.add(
            "calls", "airband-am", 10 + 30 * i, seconds=4, status="audio", file=f"ex-air-{i}.mp3"
        )
    for second, name in (
        (10, "waiting"),
        (15, "zero"),
        (40, "edge"),
        (70, "other"),
        (100, "quiet"),
        (130, "barred"),
    ):
        made.add("calls", "dmr", **calls.lamp(second, name, source=f"EX-{second}"))
    load(viewer, made, air)
    refs = keys(viewer)
    transcript_queue.register(viewer.pg, "example-v1")
    for name, model, state, score, version in (
        ("ex-air-51.mp3", AIR, "failed", None, "example-v1"),
        ("ex-lamp-zero.mp3", GENERAL, "done", 0, "example-v1"),
        ("ex-lamp-edge.mp3", GENERAL, "done", 0.5, "example-v1"),
        ("ex-lamp-other.mp3", GENERAL, "done", 0, "example-v2"),
        ("ex-lamp-quiet.mp3", GENERAL, "no speech", None, "example-v1"),
        ("ex-lamp-barred.mp3", GENERAL, "done", 0, "example-v1"),
    ):
        viewer.pg.execute(
            """INSERT INTO radio.transcript(event_key,model,version,state,text,score,attempts,
                failure,priority,settings,run_started,source,digest)
                VALUES(%s,%s,%s,%s,%s,%s,3,%s,1,'{}',now(),'openvino',%s)""",
            (
                refs[name],
                model,
                version,
                state,
                "Invented reading" if state == "done" else None,
                score,
                "invalid_audio" if state == "failed" else None,
                name,
            ),
        )
    viewer.pg.execute("UPDATE radio.call SET restricted=true WHERE mp3 LIKE '%ex-lamp-barred.mp3'")
    assert viewer.audio
    tone(viewer.audio / "ex-lamp-zero.mp3", 4)
    prepare(viewer)
    return refs


def exercise(page: Page, viewer: Viewer, *, keyboard_only: bool) -> None:
    refs = fixture(viewer)
    page.clock.set_fixed_time(calls.DAY)

    def press(control: Locator, key: str = "Enter") -> None:
        if keyboard_only:
            if not control.evaluate("node => node === document.activeElement"):
                viewer.tab_to(page, control, most=650)
            page.keyboard.press(key)
        else:
            control.click()

    def set_text(control: Locator, text: str) -> None:
        if keyboard_only:
            viewer.tab_to(page, control, most=650)
            page.keyboard.insert_text(text)
        else:
            control.fill(text)

    def model_state(name: str) -> Locator:
        return page.get_by_role("region", name="Speech transcription").get_by_role(
            "link", name=name
        )

    visit(page, viewer, "#/coverage")
    failure = model_state(f"{AIR}: 1 failed")
    expect(failure, "speech worklist is missing from Coverage").to_be_visible(timeout=20_000)
    press(failure)
    settled(page)
    expect(count(page)).to_have_text("1 call")
    assert shown(page) == [refs["ex-air-51.mp3"]]
    expect(page.get_by_role("region", name="Results")).not_to_contain_text("invalid_audio")
    page.go_back()
    expect(failure).to_be_visible()

    with page.expect_response(
        lambda r: urlsplit(r.url).path == "/api/v1/coverage/speech"
    ) as progress:
        visit(page, viewer, "#/recordings?tab=operations")
    waiting = model_state(f"{AIR}: 51 waiting")
    expect(waiting).to_be_visible()
    with page.expect_response(lambda r: urlsplit(r.url).path == f"{BASE}/count") as counted:
        press(waiting)
        settled(page)
    expected = {"model": AIR, "state": "waiting"}
    if generation := progress.value.json().get("generation"):
        expected["generation"] = generation
    assert json.loads(parse_qs(urlsplit(counted.value.url).query)["speech"][0]) == expected
    expect(count(page)).to_have_text("51 calls")
    assert shown(page) == [refs[f"ex-air-{i}.mp3"] for i in range(50, 0, -1)]
    press(page.get_by_role("button", name="Show more"))
    expect(page.locator(f"#view .rows [data-key='{refs['ex-air-0.mp3']}']")).to_be_visible()
    assert len(shown(page)) == 51
    expect(count(page)).to_have_text("51 calls")

    # Structural scope stays put when the speech form is applied. A different model version
    # and a score exactly on the exclusive boundary are both excluded.
    scope = urlencode({"from": calls.DAY.isoformat(), "freq": calls.CHANNEL})
    visit(page, viewer, f"#/calls?{scope}")
    review = page.get_by_text("Transcript status / confidence", exact=True)
    press(review)
    model = page.get_by_role("combobox", name="Speech model")
    expect(model).to_be_enabled()
    if keyboard_only:
        viewer.tab_to(page, model, most=650)
        page.keyboard.press("End")
        page.keyboard.press("Tab")
    else:
        model.select_option(GENERAL)
    expect(model).to_have_value(GENERAL)
    set_text(page.get_by_label("Model version", exact=True), "example-v1")
    set_text(page.get_by_label("Score below", exact=True), "0.5")
    with page.expect_response(
        lambda r: urlsplit(r.url).path == BASE and "speech=" in r.url
    ) as reviewed:
        press(page.get_by_role("button", name="Apply speech filter"))
    listing = reviewed.value.json()
    assert listing["total"] == 1
    zero = refs["ex-lamp-zero.mp3"]
    assert [row["key"] for row in listing["items"]] == [zero]
    result = card(page, zero)
    expect(result.get_by_text("Transcript score 0", exact=False)).to_be_visible()
    expect(page.get_by_role("button", name="Follow", exact=True)).to_have_count(0)
    expect(page.get_by_role("link", name="Open in Search", exact=True)).to_have_count(0)
    with page.expect_response(lambda r: urlsplit(r.url).path == f"{BASE}/freeze") as frozen:
        press(page.get_by_role("button", name="Tag all matches", exact=True))
    body = frozen.value.request.post_data_json
    assert isinstance(body, dict)
    assert body["speech"] == {"model": GENERAL, "version": "example-v1", "score_below": 0.5}
    assert body["marker"] == listing["marker"]
    selection = frozen.value.json()["selection"]
    assert viewer.pg.execute(
        "SELECT key FROM viewer.selection_item WHERE selection=%s", (selection,)
    ).fetchall() == [(zero,)]
    press(page.get_by_role("button", name="Cancel", exact=True))

    press(result.get_by_role("checkbox", name="Select:", exact=False), "Space")
    expect(page.get_by_role("button", name="Add to queue", exact=True)).to_be_visible()
    expect(page.get_by_role("button", name="Queue 2 calls", exact=True)).to_have_count(0)
    with page.expect_response(
        lambda r: urlsplit(r.url).path == f"/api/v1/items/{zero}/audio"
    ) as audio:
        press(result.get_by_role("button", name="Play matching calls", exact=False))
    assert audio.value.ok
    expect(page.locator("#player")).to_be_visible()

    # The displayed marker is not permission to freeze on a changed worklist.
    press(result.get_by_role("checkbox", name="Select:", exact=False), "Space")
    viewer.expected.add(f"410 for {BASE}/freeze")
    viewer.pg.execute("UPDATE radio.transcript SET score=1 WHERE digest='ex-lamp-zero.mp3'")
    with page.expect_response(lambda r: urlsplit(r.url).path == f"{BASE}/freeze") as changed:
        press(page.get_by_role("button", name="Tag all matches", exact=True))
    assert changed.value.status == 410
    expect(page.locator("#toast")).to_contain_text("worklist changed")
    expect(page.get_by_role("dialog")).to_have_count(0)

    # A pasted mixed scope must not quietly discard its word search.
    mixed = urlencode({"speech": json.dumps({"model": GENERAL}), "q": "said:invented"})
    visit(page, viewer, f"#/calls?{mixed}")
    expect(page.get_by_role("region", name="Results")).to_contain_text(
        "word search", ignore_case=True
    )
    assert shown(page) == []
    expect(page.get_by_role("combobox", name="Search the calls", exact=True)).to_be_disabled()


def check(page: Page, viewer: Viewer) -> None:
    exercise(page, viewer, keyboard_only=False)


def keyboard(page: Page, viewer: Viewer) -> None:
    exercise(page, viewer, keyboard_only=True)
