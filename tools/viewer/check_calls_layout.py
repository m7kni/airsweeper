"""Calls card hierarchy, density, grouping, filters, timeline and live follow."""

from __future__ import annotations

import re
from urllib.parse import urlsplit

from playwright.sync_api import Page, expect
from psycopg.types.json import Jsonb

from tests.viewer import data
from tests.viewer.data import calls
from tools.viewer.check_calls import card, keys, line, load
from tools.viewer.check_edits import activate
from tools.viewer.check_player import until
from tools.viewer.check_search import catch_up, count, prepare, settled, visit
from tools.viewer.run import Viewer, _watch

EDITS = True
CHANNEL = 453_125_000
CONV_HZ = CHANNEL + 12_500
OTHER_HZ = CHANNEL + 100_000
LIVE_HZ = CHANNEL + 200_000
TAG = "Example tag"


def fixture() -> list[data.Recording]:
    made = data.Recording("layout", "EX-Receiver-1", calls.SIX, CHANNEL)
    made.add("calls", "dmr", 5, channel=0, seconds=4, slot=1, code="CC 3",
             talkgroup="EX-TG-Layout", group=True, source="EX-501", status="audio",
             file="ex-layout-a.mp3")  # fmt: skip
    made.add("calls", "dmr", 12, channel=0, seconds=4, slot=1, code="CC 3",
             talkgroup="EX-TG-Layout", group=True, source="EX-502", status="audio",
             file="ex-layout-b.mp3")  # fmt: skip
    made.add("calls", "nfm", 30, channel=1, seconds=4, status="audio",
             file="ex-layout-conv.mp3", source="EX-503")  # fmt: skip
    made.add("calls", "nxdn", 50, channel=2, seconds=4, status="audio", file="ex-layout-ran.mp3",
             ran=19, slot=1, talkgroup="EX-TG-Ran", group=True, source="EX-504")  # fmt: skip
    made.add("calls", "p25", 70, channel=3, seconds=4, status="audio", file="ex-layout-nac.mp3",
             nac=293, talkgroup="EX-TG-Nac", group=True, source="EX-505")  # fmt: skip
    made.add("calls", "tetra", 90, channel=4, seconds=4, status="audio", file="ex-layout-net.mp3",
             mcc=1, mnc=2, parties=[
                 {"scheme": "tetra-ssi", "role": "sender", "value": "EX-506"},
                 {"scheme": "tetra-group", "role": "group", "value": "EX-TG-Net"},
             ])  # fmt: skip
    other = data.Recording("layout-other", "EX-Receiver-2", calls.SIX, CHANNEL + 100_000)
    other.add("calls", "nfm", 20, channel=0, seconds=4, status="audio",
              file="ex-layout-other.mp3", source="EX-507")  # fmt: skip
    return [made, other]


def exercise(page: Page, viewer: Viewer, *, keyboard_only: bool) -> None:
    load(viewer, *fixture())
    key = keys(viewer)
    parts = [
        {"start": 0, "end": 2, "text": "first words", "confidence": 0.5},
        {"start": 2, "end": 4, "text": "second words", "confidence": None},
    ]
    viewer.pg.execute(
        """INSERT INTO radio.transcript(event_key,model,version,state,text,segments,score,
            attempts,priority,settings,run_started,source,digest)
        VALUES(%s,'model-a','1','done',%s,%s,0,1,1,'{}',now(),'example','example')""",
        (key["ex-layout-a.mp3"], "first words second words", Jsonb(parts)),
    )
    prepare(viewer)
    viewer.pg.execute(
        """INSERT INTO viewer.edit(kind,subject,source,value)
        VALUES('name',%s,'owner',to_jsonb(%s::text))""",
        (f"channel:nfm:{CONV_HZ}", "Example Conventional"),
    )
    url = urlsplit(viewer.url)
    headers = {"Origin": f"{url.scheme}://{url.netloc}", "content-type": "application/json"}

    def change(kind: str, one: str, **more: object) -> None:
        reply = page.request.post(
            f"{viewer.url}api/v1/changes",
            data={"kind": kind, "value": True, "items": [{"key": one}], **more},
            headers=headers,
        )
        assert reply.ok, reply.text()

    change("tag", key["ex-layout-conv.mp3"], tag=TAG)
    change("favourite", key["ex-layout-ran.mp3"])
    page.clock.set_fixed_time(calls.DAY)
    press = activate(page, viewer, keyboard_only, most=500)
    span = "from=2025-07-10T00:00:00Z&to=2025-07-11T00:00:00Z"
    visit(page, viewer, f"#/calls?{span}")
    settled(page)
    expect(count(page)).to_have_text("6 conversations")

    # AC1: talkgroup or channel/frequency leads, speakers are compact chips and access codes are pills.
    main = card(page, key["ex-layout-a.mp3"])
    expect(main.locator(".row-title")).to_have_text("EX-TG-Layout")
    expect(main.locator(".speaker-chip")).to_have_text(["EX-501", "EX-502"])
    expect(main.locator(".call-access")).to_have_text(["TS1", "CC 3"])
    pill = main.locator(".confidence-pill")
    expect(pill).to_have_text("Confidence 0")
    expect(pill).to_have_attribute("title", "Opening call: Transcript score 0 (model-a, version 1)")
    expect(main).not_to_contain_text("Opening call:")
    conventional = card(page, key["ex-layout-conv.mp3"])
    expect(conventional.locator(".row-title")).to_have_text("Example Conventional")
    expect(conventional.locator(".row-title")).not_to_have_text("Speaker not known")
    expect(card(page, key["ex-layout-ran.mp3"])).to_contain_text("RAN 19")
    expect(card(page, key["ex-layout-nac.mp3"])).to_contain_text("NAC 293")
    expect(card(page, key["ex-layout-net.mp3"])).to_contain_text("Network 1:2")

    # AC2: persisted compact rows and client-side grouping.
    compact = page.get_by_role("checkbox", name="Compact rows", exact=True)
    expect(compact).not_to_be_checked()
    press(compact)
    expect(compact).to_be_checked()
    expect(page.locator(".calls-results")).to_have_class("calls-results compact")
    page.reload()
    settled(page)
    expect(page.get_by_role("checkbox", name="Compact rows", exact=True)).to_be_checked()
    expect(page.locator(".calls-results")).to_have_class("calls-results compact")
    group = page.get_by_role("combobox", name="Group by", exact=True)
    group.select_option("talkgroup")
    expect(page.locator(".call-group h3")).to_have_count(5)
    expect(page.locator(".call-group h3").filter(has_text="EX-TG-Layout")).to_contain_text(
        "1 loaded"
    )
    expect(page.locator(".call-group h3").filter(has_text="No talkgroup")).to_contain_text(
        "2 loaded"
    )
    group.select_option("channel")
    expect(page.locator(".call-group h3")).to_have_count(6)
    expect(page.locator(".call-group h3").filter(has_text="Example Conventional")).to_contain_text(
        "1 loaded"
    )
    # A saved grouping must not empty the individual Calls tab when returning to it.
    group.select_option("talkgroup")
    expect(page.locator(".call-group h3")).to_have_count(5)
    switch = page.get_by_role("group", name="What to list")
    press(switch.get_by_role("button", name="Calls"))
    expect(count(page)).to_have_text("7 items")
    expect(page.locator(".rows li.row")).to_have_count(7)
    press(page.get_by_role("navigation", name="Main").get_by_role("link", name="Home"))
    expect(page.get_by_role("heading", name="Home", level=1)).to_be_visible()
    page.go_back()
    settled(page)
    expect(count(page)).to_have_text("7 items")
    expect(page.locator(".rows li.row")).to_have_count(7)
    expect(page.locator(".call-group")).to_have_count(0)
    press(switch.get_by_role("button", name="Conversations"))
    settled(page)
    expect(count(page)).to_have_text("6 conversations")
    group = page.get_by_role("combobox", name="Group by", exact=True)
    group.select_option("")

    # AC2: receiver, tag, favourite, access-code filters and the searchable channel picker.
    side = page.get_by_role("group", name="Filters", exact=True)

    def remove_filter(label: str) -> None:
        press(page.get_by_role("button", name=f"Remove the filter {label}", exact=True))
        expect(count(page)).to_have_text("6 conversations")

    receiver = side.get_by_role("combobox", name="Receiver", exact=True)
    receiver.select_option("EX-Receiver-2")
    expect(count(page)).to_have_text("1 conversation")
    expect(card(page, key["ex-layout-other.mp3"])).to_be_visible()
    remove_filter("Receiver: EX-Receiver-2")
    tag = side.get_by_role("combobox", name="Tag", exact=True)
    tag.select_option(TAG)
    expect(count(page)).to_have_text("1 conversation")
    expect(card(page, key["ex-layout-conv.mp3"])).to_be_visible()
    remove_filter(f"Tag: {TAG}")
    favourite = side.get_by_role("checkbox", name="Favourite only", exact=True)
    press(favourite)
    expect(count(page)).to_have_text("1 conversation")
    expect(card(page, key["ex-layout-ran.mp3"])).to_be_visible()
    remove_filter("Has: Favourite")

    access = side.locator(".call-access-controls")
    if not access.evaluate("el => el.open"):
        press(access.locator("summary"))

    def access_filter(name: str, value: str, label: str, wanted: str) -> None:
        if not access.evaluate("el => el.open"):
            press(access.locator("summary"))
        box = access.get_by_role("combobox", name=name, exact=True)
        if keyboard_only:
            viewer.tab_to(page, box, most=400)
            page.keyboard.insert_text(value)
        else:
            box.fill(value)
        press(access.get_by_role("button", name="Apply access codes"))
        expect(count(page)).to_have_text("1 conversation")
        expect(card(page, key[wanted])).to_be_visible()
        remove_filter(label)

    access_filter("RAN", "19", "RAN: 19", "ex-layout-ran.mp3")
    access_filter("NAC", "293", "NAC: 293", "ex-layout-nac.mp3")
    access_filter("Network", "1:2", "Network: 1:2", "ex-layout-net.mp3")

    channel_box = side.get_by_role("combobox", name="Single channel", exact=True)
    expect(channel_box).to_be_enabled()
    labels = page.locator("#c-channel-list option").evaluate_all(
        "all => all.map(one => one.textContent)"
    )
    assert any(
        "Example Conventional" in label and "453.1375 MHz" in label and "nfm" in label
        for label in labels
    ), labels
    if keyboard_only:
        viewer.tab_to(page, channel_box, most=400)
        page.keyboard.insert_text("Example Conventional")
    else:
        channel_box.fill("Example Conventional")
    channel_box.press("Enter")
    expect(count(page)).to_have_text("1 conversation")
    expect(card(page, key["ex-layout-conv.mp3"])).to_be_visible()
    remove_filter("Frequency 453.1375 MHz, exactly")

    # AC3: structured header, turn chips and the proportional clickable timeline.
    press(main.locator("[data-open]"))
    panel = page.locator("#panel")
    conversation = panel.locator(".conversation")
    expect(conversation.locator(".conv-talkgroup")).to_have_text("EX-TG-Layout")
    expect(conversation.locator(".conv-chips")).to_contain_text("DMR")
    expect(conversation.locator(".conv-chips")).to_contain_text("TS1")
    expect(conversation.locator(".conv-chips")).to_contain_text("CC 3")
    expect(conversation.locator(".conv-chips")).to_contain_text("Duration")
    expect(conversation.locator(".conv-speakers .speaker-chip")).to_have_text(["EX-501", "EX-502"])
    first_turn = line(page, key["ex-layout-a.mp3"])
    expect(first_turn.locator(".turn-head .speaker")).to_have_text("EX-501")
    expect(first_turn.locator(".turn-head .turn-access")).to_have_text(["TS1", "CC 3"])
    expect(first_turn.locator(".segment-pill")).to_have_count(2)
    timeline = conversation.locator(".turn-timeline")
    segments = timeline.locator(".timeline-seg")
    expect(segments).to_have_count(2)
    expect(timeline.locator(".timeline-gap")).to_have_count(1)
    page.evaluate("""() => {
        window.played = null;
        document.addEventListener('viewer:play', event => {
            event.stopImmediatePropagation(); event.preventDefault(); window.played = event.detail;
        }, { capture: true, once: true });
    }""")
    press(segments.nth(1))
    until(page, "window.played !== null")
    played = page.evaluate("window.played")
    assert played["start"] == 1
    assert [one["key"] for one in played["calls"]] == [
        key["ex-layout-a.mp3"],
        key["ex-layout-b.mp3"],
    ]
    page.evaluate("""() => {
        window.played = null;
        document.addEventListener('viewer:play', event => {
            event.stopImmediatePropagation(); event.preventDefault(); window.played = event.detail;
        }, { capture: true, once: true });
    }""")
    press(segments.nth(0))
    until(page, "window.played !== null")
    assert page.evaluate("window.played")["start"] == 0
    for name, label in (("summary", "Summary"), ("edits", "Edits"), ("identities", "Identities")):
        jump = conversation.get_by_role("button", name=label, exact=True)
        expect(jump).to_be_visible()
        press(jump)
        target = panel.locator(f"#panel-{name}")
        expect(target).to_have_count(1)
        expect(target.locator("h3, summary, h2").first).to_be_focused()

    # AC2: Live follow refreshes the filtered list without losing its filter.
    browser = page.context.browser
    assert browser
    with browser.new_context(color_scheme=viewer.theme) as context:
        faults = _watch(context, viewer.url, viewer.expected)
        tab = context.new_page()
        tab.add_init_script("delete window.EventSource")
        tab.clock.install()
        visit(tab, viewer, f"#/calls?type=nfm&{span}")
        settled(tab)
        expect(tab.locator(".rows .conv")).to_have_count(2)
        follow = tab.get_by_role("checkbox", name="Live follow", exact=True)
        follow.check()
        later = data.Recording("layout-live", "EX-Receiver-3", calls._at(20), LIVE_HZ)
        later.add("calls", "nfm", 10, channel=0, seconds=4, status="audio",
                  file="ex-layout-live.mp3", source="EX-508")  # fmt: skip
        load(viewer, later)
        catch_up(viewer)
        tab.clock.fast_forward(31_000)
        expect(tab.locator(".rows .conv")).to_have_count(3)
        expect(tab).to_have_url(re.compile(r"type=nfm"))
        expect(tab.locator(".active")).to_contain_text("From")
        expect(card(tab, keys(viewer)["ex-layout-live.mp3"])).to_be_visible()
        assert not faults, faults


def check(page: Page, viewer: Viewer) -> None:
    exercise(page, viewer, keyboard_only=False)


def keyboard(page: Page, viewer: Viewer) -> None:
    exercise(page, viewer, keyboard_only=True)
