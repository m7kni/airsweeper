"""Find a call, play its whole conversation from the result, and read how the calls were joined."""

from __future__ import annotations

import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

from playwright.sync_api import Locator, Page, expect

from airsweeper import listen_conversations, listen_search, listen_store
from tests.viewer import data
from tests.viewer.data import calls
from tools.viewer.check_search import catch_up, count, prepare, rows, settled, shown, stored, visit
from tools.viewer.run import Viewer

SOUND = True  # run.py gives the viewer a folder for stored sound
CALL = "e.kind='call'"
IN_CALLS = "EXISTS(SELECT FROM call c WHERE c.event_id=e.id AND {})"


def load(viewer: Viewer, *recordings: data.Recording) -> None:
    """Load these and group all calls again, as the search copy's own loader does."""
    viewer.pg.execute("SET search_path=radio,public")
    with TemporaryDirectory() as folder:
        for made in recordings:
            path = Path(folder) / f"{made.name}.db"
            with listen_store.run(path, {}) as (db, run):
                listen_store.insert(db, run, data.AUDIO, made.rows, made.source)
            listen_search.sync(viewer.pg, path)
            viewer.pg.execute("SET search_path=radio,public")
    with viewer.pg.transaction():
        listen_conversations.rebuild(viewer.pg, replica=True)
    viewer.pg.execute("GRANT SELECT ON ALL TABLES IN SCHEMA radio TO viewer_read")


def keys(viewer: Viewer) -> dict[str, str]:
    found = viewer.pg.execute("SELECT event_key,mp3,status FROM call JOIN event ON id=event_id")
    return {Path(mp3).name if mp3 else status: key for key, mp3, status in found}


def begin(page: Page, viewer: Viewer) -> dict[str, str]:
    """Load the calls, make a short tone for each stored one, and go to the day after."""
    load(viewer, *calls.recordings())
    key = keys(viewer)
    calls.transcripts(viewer.pg, key)
    prepare(viewer)
    assert viewer.audio
    for old in viewer.audio.iterdir():
        old.unlink()
    tones = [name for name in key if name.startswith(("ex-lamp", "ex-night"))]
    for number, name in enumerate(sorted([*tones, "ex-lamp-zero.mp3"])):
        tone = f"sine=frequency={300 + 60 * number}:duration=0.7"
        subprocess.run(
            ["ffmpeg", "-nostdin", "-loglevel", "error", "-f", "lavfi", "-i", tone, viewer.audio / name],
            check=True, timeout=60,
        )  # fmt: skip
    page.clock.set_fixed_time(calls.DAY)
    visit(page, viewer, "#/calls")
    settled(page)
    return key


def talk(page: Page) -> Locator:
    return page.get_by_role("list", name="Calls in time order")


def line(page: Page, key: str) -> Locator:
    return talk(page).locator(f"[data-call='{key}']")


def order(page: Page) -> list[str]:
    return talk(page).locator("[data-call]").evaluate_all("all => all.map(one => one.dataset.call)")


def status(page: Page) -> Locator:
    return page.locator(".conversation [role=status]")


def is_whole(page: Page, key: dict[str, str]) -> None:
    """The conversation of the third call, with every mark that it needs."""
    names = [key[f"ex-lamp-{name}.mp3"] for name in ("one", "two", "copy", "three")]
    one, two, copy, three = names
    expect(line(page, three)).to_be_visible()
    assert order(page) == [*names, key["audio"]]
    marked = talk(page).locator("[aria-current]")
    expect(marked).to_have_count(1)
    expect(marked).to_have_attribute("data-call", three)
    expect(marked).to_contain_text("This call")
    expect(marked).to_contain_text(calls.WORDS)
    for name, who, at in ((one, "EX-301", "17:59:50"), (two, "EX-302", "17:59:55"), (three, "EX-301", "18:00:01")):  # fmt: skip
        expect(line(page, name)).to_contain_text(who)
        expect(line(page, name)).to_contain_text(at)
    expect(line(page, copy)).to_contain_text("Copy: the same call, heard by EX-Receiver-2")
    expect(line(page, key["audio"])).to_contain_text("No sound was stored")
    joins = talk(page).locator(".join")
    expect(joins).to_have_count(3)
    expect(joins.first).to_have_text("1.0 s pause. Joined by a guess")
    expect(page.locator(".conversation")).to_contain_text("4 calls, 1 copy, DMR")
    # The states of the text that is not there differ.
    expect(line(page, one)).to_contain_text("Transcript failed")
    expect(line(page, two)).to_contain_text("Transcript is waiting")
    expect(line(page, key["audio"])).to_contain_text("No transcript is possible")
    expect(page.locator(".conversation")).to_contain_text("automatic text and may contain mistakes")


def has_edge(page: Page, key: dict[str, str]) -> None:
    """The calls before the chosen time are beyond one clear line."""
    parts = talk(page).locator("[data-call], .edge")
    where = parts.evaluate_all("all => all.map(one => one.dataset.call || 'edge')")
    names = [key[f"ex-lamp-{name}.mp3"] for name in ("one", "two", "copy", "three")]
    assert where == [*names[:3], "edge", names[3], key["audio"]]
    expect(talk(page).locator(".edge")).to_contain_text("Your time range starts here, Thu 10 Jul")
    expect(talk(page).locator(".edge")).to_contain_text("18:00:00")


def evening(page: Page, viewer: Viewer, key: dict[str, str]) -> None:
    """Yesterday evening ends at midnight in London, between the two calls of the night."""
    six, midnight = calls.SIX, calls.MIDNIGHT
    inside = stored(viewer, f"{CALL} AND e.t>=%s AND e.t<%s", six, midnight)
    expect(count(page)).to_have_text(f"{len(inside)} items")
    assert shown(page) == inside
    assert key["ex-night-late.mp3"] in inside and key["ex-night-early.mp3"] not in inside
    expect(rows(page).first).to_contain_text("23:59:50")
    expect(rows(page).last).to_contain_text("18:00:01")
    expect(page.locator("#view")).to_contain_text("BST")


def check(page: Page, viewer: Viewer) -> None:
    key = begin(page, viewer)
    asked: list[str] = []
    page.on("request", lambda one: asked.append(one.url) if "/audio?" in one.url else None)
    three = key["ex-lamp-three.mp3"]

    page.get_by_role("button", name="Yesterday evening").click()
    expect(page.locator(".active")).to_contain_text("From")
    settled(page)
    evening(page, viewer, key)

    page.get_by_role("searchbox", name="Search the calls").fill("lantern")
    page.get_by_role("searchbox", name="Search the calls").press("Enter")
    expect(count(page)).to_have_text("1 item")
    assert shown(page) == [three]
    page.get_by_role("button", name="Play conversation:").click()
    is_whole(page, key)
    has_edge(page, key)
    expect(status(page)).to_have_text("The end of the conversation.", timeout=15_000)
    # In order, without the copy, and without the call that has no sound.
    heard = [one.split("/items/")[1].split("/")[0] for one in asked]
    assert list(dict.fromkeys(heard)) == [key[f"ex-lamp-{n}.mp3"] for n in ("one", "two", "three")]

    why = page.get_by_text("Why these calls are together")
    reason = page.locator(".conversation details")
    expect(reason.get_by_text("Rule version")).to_be_hidden()
    why.click()
    expect(reason).to_contain_text("They are calls to one talkgroup")
    expect(reason).to_contain_text("Longest pause3.0 s")
    expect(reason).to_contain_text(f"Rule version{listen_conversations.VERSION}")

    a_player_takes_over(page, key)
    links(page, viewer, key)
    midnight(page, viewer, key)
    a_file_that_went(page, viewer, key)
    secret(page, viewer, key)
    filters(page, viewer)
    a_long_one(page, viewer)
    # Search has the same button.
    visit(page, viewer, "#/search?q=lantern")
    page.get_by_role("button", name="Play conversation:").click()
    expect(line(page, three)).to_be_visible()


def a_file_that_went(page: Page, viewer: Viewer, key: dict[str, str]) -> None:
    """The row still names a file. The page says what is wrong with that call, and plays the other."""
    early = key["ex-night-early.mp3"]
    assert viewer.audio
    (viewer.audio / "ex-night-early.mp3").unlink()
    viewer.expected.add(f"404 for /api/v1/items/{early}/audio")
    page.get_by_role("button", name="Play conversation", exact=True).click()
    expect(status(page)).to_have_text("The end. Some calls could not be played.", timeout=15_000)
    expect(line(page, early).locator(".badge.bad")).to_be_visible()
    expect(talk(page).locator(".badge.bad")).to_have_count(1)


def a_player_takes_over(page: Page, key: dict[str, str]) -> None:
    """The next player needs only one event."""
    page.evaluate(
        """() => document.addEventListener('viewer:play', (event) => {
            event.preventDefault(); window.played = event.detail; }, { once: true })"""
    )
    line(page, key["ex-lamp-three.mp3"]).get_by_role("button", name="Play from the call").click()
    played = page.evaluate("window.played")
    assert [one["key"] for one in played["calls"]] == [
        key[f"ex-lamp-{name}.mp3"] for name in ("one", "two", "three")
    ]
    assert played["start"] == 2
    assert set(played["calls"][0]) == {"key", "rec", "t", "seconds", "who"}


def links(page: Page, viewer: Viewer, key: dict[str, str]) -> None:
    """The address of any call opens its conversation, also after an earlier call was added."""
    line(page, key["ex-lamp-one.mp3"]).get_by_role("button", name="EX-301").click()
    expect(line(page, key["ex-lamp-one.mp3"])).to_have_attribute("aria-current", "true")
    address = page.url
    load(viewer, calls.recordings(calls.lamp(45, "zero", source="EX-303"))[0])
    catch_up(viewer)
    zero = keys(viewer)["ex-lamp-zero.mp3"]
    page.goto("about:blank")
    page.goto(address)
    expect(line(page, zero)).to_be_visible()
    assert order(page)[:2] == [zero, key["ex-lamp-one.mp3"]]
    expect(talk(page).locator("[aria-current]")).to_have_attribute(
        "data-call", key["ex-lamp-one.mp3"]
    )


def midnight(page: Page, viewer: Viewer, key: dict[str, str]) -> None:
    """One conversation on two days, and one line where yesterday ends."""
    visit(page, viewer, "#/calls")
    settled(page)
    page.get_by_role("button", name="Yesterday evening").click()
    expect(page.locator(".active")).to_contain_text("From")
    rows(page).first.click()
    expect(line(page, key["ex-night-early.mp3"])).to_contain_text("00:00:02")
    expect(line(page, key["ex-night-late.mp3"])).to_contain_text("No speech was heard")
    days = talk(page).locator(".day")
    expect(days).to_have_text(["Thu 10 Jul", "Fri 11 Jul"])
    expect(talk(page).locator(".edge")).to_contain_text("Your time range ends here, Fri 11 Jul")
    expect(talk(page).locator(".join")).to_have_text("4.0 s pause. Joined by a guess")


def a_long_one(page: Page, viewer: Viewer) -> None:
    """A conversation that comes in parts. To play it loads all of it, also after a new grouping."""
    load(viewer, calls.long())
    every = [keys(viewer)[f"ex-long-{i}.mp3"] for i in range(450)]
    visit(page, viewer, f"#/calls?item={every[225]}")
    expect(line(page, every[225])).to_have_attribute("aria-current", "true")
    first = order(page)
    assert every[225] in first and len(first) < 450
    page.get_by_role("button", name="earlier calls").click()
    expect(line(page, every[0])).to_be_attached()
    assert order(page) == every[: len(order(page))]
    load(viewer, calls.long(451, first=6))
    every.insert(0, keys(viewer)["ex-long-0.mp3"])
    page.evaluate(
        """() => document.addEventListener('viewer:play', (event) => {
            event.preventDefault(); window.played = event.detail; }, { once: true })"""
    )
    page.get_by_role("button", name="Play conversation", exact=True).click()
    expect(line(page, every[0])).to_be_attached()
    expect(line(page, every[-1])).to_be_attached()
    assert [one["key"] for one in page.evaluate("window.played")["calls"]] == every
    assert order(page) == every


def secret(page: Page, viewer: Viewer, key: dict[str, str]) -> None:
    """An encrypted call is listed. It has details, and nothing to play or read."""
    visit(page, viewer, "#/calls?field.status=encrypted-skip&from=2025-07-10T00:00Z")
    settled(page)
    assert shown(page) == [key["encrypted-skip"]]
    expect(page.get_by_role("button", name="Play conversation:")).to_have_count(0)
    rows(page).first.click()
    mine = line(page, key["encrypted-skip"])
    expect(mine).to_contain_text("Encrypted, details only")
    expect(mine).to_contain_text("EX-303")
    expect(page.locator(".conversation")).to_contain_text("colour code 5")
    expect(page.locator(".conversation").get_by_role("button", name="Play")).to_have_count(0)
    expect(page.locator(".conversation .said")).to_have_count(0)


def filters(page: Page, viewer: Viewer) -> None:
    party = """EXISTS(SELECT FROM event_party x JOIN party q ON q.id=x.party_id
        WHERE x.event_id=e.id AND q.value='{}')"""
    visit(page, viewer, "#/calls")
    settled(page)
    everything = stored(viewer, CALL)
    expect(count(page)).to_have_text(f"{len(everything)} items")
    side = page.get_by_role("group", name="Filters")

    def expects(where: str) -> None:
        inside = stored(viewer, f"{CALL} AND {where}")
        assert 0 < len(inside) < len(everything), where
        expect(count(page)).to_have_text(f"{len(inside)} item{'s' if len(inside) > 1 else ''}")
        assert shown(page) == inside[:50], where
        page.get_by_role("button", name="Clear all").click()
        expect(page.locator(".active")).to_be_hidden()
        expect(count(page)).to_have_text(f"{len(everything)} items")

    for label, value, where in (
        ("Status", "failed", IN_CALLS.format("c.status='failed'")),
        ("Slot", "2", IN_CALLS.format("c.slot=2")),
        ("Colour code", "3", IN_CALLS.format("c.colour=3")),
        ("Encrypted", "yes", "e.encrypted"),
        ("Encrypted", "no", "NOT e.encrypted"),
    ):
        side.get_by_role("combobox", name=label, exact=True).select_option(value)
        expects(where)
    side.get_by_label("Has sound").check()
    expects(IN_CALLS.format("c.mp3 IS NOT NULL"))
    side.get_by_label("Length from, in seconds").fill("8")
    side.get_by_label("Length below, in seconds").fill("9")
    side.get_by_label("Length below, in seconds").press("Enter")
    expects("e.seconds>=8 AND e.seconds<9")
    for label, value in (("Talkgroup", calls.GROUP), ("Radio", "EX-303")):
        side.get_by_label(f"{label}, number or name").fill(value)
        side.get_by_label(f"{label}, number or name").press("Enter")
        expects(party.format(value))
    side.get_by_label("Radio, number or name").fill("EX-nobody")
    side.get_by_label("Radio, number or name").press("Enter")
    expect(side.get_by_role("alert")).to_contain_text("No call has a radio called EX-nobody")
    # Two together, and a mistake that keeps the results.
    side.get_by_role("combobox", name="Slot", exact=True).select_option("1")
    settled(page)
    side.get_by_role("combobox", name="Status", exact=True).select_option("audio")
    expects(IN_CALLS.format("c.slot=1 AND c.status='audio'"))
    viewer.expected.add("400 for /api/v1/search")
    page.get_by_role("searchbox", name="Search the calls").fill('"not closed')
    page.get_by_role("searchbox", name="Search the calls").press("Enter")
    expect(page.locator("#q-problem")).to_be_visible()
    expect(rows(page).first).to_be_visible()


def keyboard(page: Page, viewer: Viewer) -> None:
    key = begin(page, viewer)
    viewer.tab_to(page, page.get_by_role("button", name="Yesterday evening"))
    page.keyboard.press("Enter")
    expect(page.locator(".active")).to_contain_text("From")
    settled(page)
    evening(page, viewer, key)
    viewer.tab_to(page, page.get_by_role("searchbox", name="Search the calls"))
    page.keyboard.type("lantern")
    page.keyboard.press("Enter")
    expect(count(page)).to_have_text("1 item")
    viewer.tab_to(page, page.get_by_role("button", name="Play conversation:"))
    page.keyboard.press("Enter")
    is_whole(page, key)
    has_edge(page, key)
    expect(status(page)).to_have_text("The end of the conversation.", timeout=15_000)
    viewer.tab_to(page, page.locator(".conversation summary"))
    page.keyboard.press("Enter")
    expect(page.locator(".conversation details")).to_contain_text("They are calls to one talkgroup")
    four = line(page, key["audio"]).get_by_role("button")
    viewer.tab_to(page, four)
    page.keyboard.press("Enter")
    expect(line(page, key["audio"])).to_have_attribute("aria-current", "true")
