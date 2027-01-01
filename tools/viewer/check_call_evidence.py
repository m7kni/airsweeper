"""Filter invented calls by evidence without changing what their conversations contain."""

from playwright.sync_api import Page, expect

from tests.viewer import data
from tests.viewer.data import calls
from tools.viewer.check_calls import card, keys, load
from tools.viewer.check_edits import activate
from tools.viewer.check_search import count, prepare, rows, shown, visit, wait_for
from tools.viewer.run import Viewer

FREQ = 161_287_501
DMR = FREQ + 12_500


def exercise(page: Page, viewer: Viewer, *, keyboard_only: bool) -> None:
    made = data.Recording("call-evidence", "EX-Receiver-1", calls.SIX, FREQ)
    for second, name, fields in (
        (4, "clip", {"ctcss_hz": 88.5, "dcs_code": "023", "audio_peak_dbfs": 0}),
        (26, "lower", {"ctcss_hz": 88.5, "dcs_code": "025", "audio_peak_dbfs": -24}),
        (50, "absent", {}),
    ):
        made.add("calls", "nfm", second, seconds=4, status="audio", file=f"ex-{name}.mp3", **fields)
    for second, name, evidence in (
        (80, "observed", "stored clear copy"),
        (86, "sibling", "embedded LC"),
    ):
        made.add(
            "calls", "dmr", second, channel=1, seconds=4, status="audio", file=f"ex-{name}.mp3",
            slot=1, code="CC 3", talkgroup="EX-TG-Evidence", group=True, source="EX-10",
            encrypted=False, privacy_evidence=evidence,
        )  # fmt: skip
    made.add(
        "calls", "dmr", 200, channel=1, seconds=4, status="encrypted-skip",
        encrypted=True, privacy_evidence="PI header", audio_peak_dbfs=-4,
    )  # fmt: skip
    load(viewer, made)
    prepare(viewer)
    key = keys(viewer)
    press = activate(page, viewer, keyboard_only)
    page.set_viewport_size({"width": 1366, "height": 900})
    filters = page.get_by_role("group", name="Filters", exact=True)
    results = page.get_by_role("region", name="Results")
    visit(page, viewer, f"#/calls?tab=calls&freq={FREQ}&type=nfm")
    expect(count(page)).to_have_text("3 items")
    disclosure = filters.get_by_text("Call evidence", exact=True)
    assert disclosure.is_visible(), "Calls has no Call evidence filter group"
    press(disclosure)
    evidence = filters.get_by_role("combobox", name="DMR privacy evidence", exact=True)
    assert not evidence.is_visible(), "DMR privacy evidence is available for a non-DMR scope"
    expect(filters.get_by_role("combobox", name="Slot", exact=True)).to_be_hidden()

    def fill(name: str, value: str) -> None:
        box = filters.get_by_role("textbox", name=name, exact=True)
        if keyboard_only:
            viewer.tab_to(page, box)
            page.keyboard.insert_text(value)
            page.keyboard.press("Enter")
        else:
            box.fill(value)
            press(filters.get_by_role("button", name="Apply call evidence"))

    expect(results.get_by_text("CTCSS 88.5 Hz", exact=True)).to_have_count(2)
    expect(results.get_by_text("DCS 023", exact=True)).to_be_visible()
    expect(results.get_by_text("Audio peak 0 dBFS", exact=True)).to_be_visible()
    expect(results.get_by_text("Audio peak -24 dBFS", exact=True)).to_be_visible()
    expect(results.get_by_text("Audio peak", exact=False)).to_have_count(2)
    fill("CTCSS tone (Hz)", "88.5")
    expect(count(page)).to_have_text("2 items")
    assert shown(page) == [key["ex-lower.mp3"], key["ex-clip.mp3"]]
    fill("DCS code", "023")
    expect(count(page)).to_have_text("1 item")
    assert shown(page) == [key["ex-clip.mp3"]]
    press(page.get_by_role("button", name="Remove the filter DCS code: 023"))
    expect(count(page)).to_have_text("2 items")
    fill("Minimum audio peak (dBFS)", "0")
    expect(count(page)).to_have_text("1 item")
    assert shown(page) == [key["ex-clip.mp3"]]

    # The result, selected actions and the player receive the same call, not the other rows.
    press(results.get_by_role("checkbox", name="Select all 1 shown"))
    expect(results.get_by_role("button", name="Add to queue", exact=True)).to_be_visible()
    page.evaluate("""document.addEventListener('viewer:play', event => {
        event.stopImmediatePropagation(); event.preventDefault(); window.played = event.detail.calls;
    }, { capture: true, once: true })""")
    press(page.get_by_role("button", name="Play all", exact=True))
    wait_for(page, lambda: page.evaluate("Array.isArray(window.played)"), "Play all sent no calls")
    assert page.evaluate("window.played.map(call => call.key)") == [key["ex-clip.mp3"]]
    press(results.get_by_role("link", name="Open in Search", exact=True))
    expect(count(page)).to_have_text("1 item")
    assert shown(page) == [key["ex-clip.mp3"]]
    page.go_back()
    expect(count(page)).to_have_text("1 item")
    expect(filters.get_by_role("textbox", name="Minimum audio peak (dBFS)")).to_have_value("0")
    expect(results.get_by_role("checkbox", name="1 selected", exact=True)).to_be_checked()

    visit(page, viewer, f"#/calls?freq={DMR}&type=dmr&field.slot=1&field.colour=3")
    expect(count(page)).to_have_text("1 conversation")
    press(disclosure)
    expect(evidence).to_be_visible()
    if keyboard_only:
        viewer.tab_to(page, evidence)
        page.keyboard.press("s")  # The only evidence value starting with S.
    else:
        evidence.select_option("stored clear copy")
    expect(evidence).to_have_value("stored clear copy")
    together = card(page, key["ex-observed.mp3"])
    expect(together).to_contain_text("1 of 2 calls matches")
    expect(together.get_by_text("Matching call evidence:", exact=True)).to_be_visible()
    expect(
        together.get_by_text("DMR privacy evidence: stored clear copy", exact=True)
    ).to_be_visible()
    expect(together.get_by_text("DMR privacy evidence: embedded LC", exact=True)).to_have_count(0)
    expect(together.get_by_text("Encrypted", exact=True)).to_have_count(0)
    press(together.locator("button[data-open]"))
    expect(page.locator("#panel").get_by_text("DMR privacy evidence", exact=True)).to_be_visible()
    # At the docked width the rail is a popover. Its first identity controls must still fit.
    press(filters.get_by_text("Filters", exact=True))
    expect(filters.get_by_label("Talkgroup, number or name")).to_be_in_viewport()
    expect(filters.get_by_label("Radio, number or name")).to_be_in_viewport()

    # Availability is separate. An encrypted call discloses its clear-header privacy
    # evidence, not peak or another call's embedded LC.
    visit(page, viewer, f"#/calls?tab=calls&freq={DMR}&encrypted=yes&call_visibility=all")
    expect(count(page)).to_have_text("1 item")
    expect(rows(page).get_by_text("Encrypted", exact=True)).to_be_visible()
    expect(rows(page).get_by_text("DMR privacy evidence: PI header", exact=True)).to_be_visible()
    expect(rows(page).get_by_text("DMR privacy evidence: embedded LC", exact=False)).to_have_count(
        0
    )
    expect(rows(page).get_by_text("Audio peak", exact=False)).to_have_count(0)

    # A typed restriction also hides DMR controls, without clearing a loaded privacy filter.
    visit(
        page,
        viewer,
        f"#/calls?tab=calls&freq={FREQ}&q=type:nfm&field.privacy_evidence=stored+clear+copy",
    )
    expect(count(page)).to_have_text("0 items")
    expect(filters.get_by_role("combobox", name="Slot", exact=True)).to_be_hidden()
    expect(evidence).to_be_hidden()
    loaded = results.get_by_role(
        "button", name="Remove the filter DMR privacy evidence: stored clear copy"
    )
    expect(loaded).to_be_visible()
    fill("Minimum audio peak (dBFS)", "-24")
    expect(
        results.get_by_role("button", name="Remove the filter Audio peak: at least -24 dBFS")
    ).to_be_visible()
    expect(loaded).to_be_visible()
    expect(count(page)).to_have_text("0 items")
    press(loaded)
    expect(count(page)).to_have_text("2 items")
    expect(evidence).to_be_hidden()

    # Editing the live query to allow DMR brings back the select, even if no DMR row matches.
    query = page.get_by_label("Search the calls", exact=True)
    if keyboard_only:
        viewer.tab_to(page, query)
        page.keyboard.press("ControlOrMeta+a")
        page.keyboard.insert_text("(type:nfm OR type:dmr)")
    else:
        query.fill("(type:nfm OR type:dmr)")
    page.keyboard.press("Enter")
    expect(evidence).to_be_visible()
    expect(evidence).to_have_value("")
    expect(count(page)).to_have_text("2 items")


def check(page: Page, viewer: Viewer) -> None:
    exercise(page, viewer, keyboard_only=False)


def keyboard(page: Page, viewer: Viewer) -> None:
    exercise(page, viewer, keyboard_only=True)
