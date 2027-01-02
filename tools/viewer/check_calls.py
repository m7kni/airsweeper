"""Find a call, play its whole conversation from the result, and read how the calls were joined."""

from __future__ import annotations

import asyncio
import re
import subprocess
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from playwright.sync_api import Locator, Page, expect

from airsweeper import listen_conversations, listen_search, listen_store
from airsweeper.viewer.db import Database
from airsweeper.viewer.refresh import search_items
from tests.viewer import data
from tests.viewer.data import calls
from tools.viewer import check_search
from tools.viewer.check_search import (
    catch_up,
    count,
    everything,
    prepare,
    rows,
    settled,
    shown,
    stored,
    visit,
    wait_for,
)
from tools.viewer.run import Viewer

EDITS = True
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
    expect(count(page)).to_contain_text("conversations")
    return key


def cards(page: Page) -> Locator:
    return page.locator("#view .rows .conv")


def card(page: Page, key: str) -> Locator:
    """The card of the conversation that has this call."""
    return page.locator(f"#view .rows .conv[data-keys~='{key}']")


def conversations(page: Page, viewer: Viewer, key: dict[str, str]) -> None:
    """One card for each conversation, with who, where, when, how long, how many and the words."""
    [(every,)] = viewer.pg.execute(
        """SELECT count(DISTINCT coalesce(m.conversation,e.event_key)) FROM event e
        LEFT JOIN conversation_members m ON m.call=e.id WHERE e.kind='call'"""
    ).fetchall()
    expect(count(page)).to_have_text(f"{every} conversations")
    whole = everything(page)
    assert len(whole) == len(set(whole)) == every, "a conversation is there twice or not at all"
    three = key["ex-lamp-three.mp3"]
    main = card(page, three)
    expect(main).to_have_count(1)
    expect(main.locator(".row-title")).to_have_text(calls.GROUP)
    expect(main.locator(".speaker-chip")).to_have_text(["EX-301", "EX-302"])
    expect(main.locator(".call-access")).to_have_text(["TS1", "CC 3"])
    for words in (calls.GROUP, "451.000 MHz", "4 calls", "17:59:50", "Thu 10 Jul", f"First words: {calls.WORDS}"):  # fmt: skip
        expect(main).to_contain_text(words)
    shut = card(page, key["encrypted-skip"])
    expect(shut).to_contain_text("EX-303")
    expect(shut).to_contain_text("Encrypted")
    expect(shut.locator(".words")).to_have_count(0)
    expect(shut.get_by_role("button", name="Play conversation:")).to_have_count(0)

    # Selecting a card selects its calls, without the copy.
    main.get_by_role("checkbox").check()
    expect(page.locator(".rbar .ck")).to_have_text("1 selected, 4 calls")
    main.get_by_role("checkbox").uncheck()

    # A search: the card says how many of its calls fit, and marks the words.
    query = page.get_by_role("combobox", name="Search the calls", exact=True)
    query.fill("lantern")
    query.press("Enter")
    expect(count(page)).to_have_text("1 conversation")
    expect(main).to_contain_text("1 of 4 calls matches")
    expect(main.locator("mark")).to_have_text("lantern")
    main.get_by_role("button", name="Play conversation:").click()
    is_whole(page, key)
    expect(status(page)).to_have_text("The end of the queue.", timeout=15_000)
    expect(main).to_have_class("row conv open")
    line(page, key["ex-lamp-one.mp3"]).get_by_role("button", name="EX-301").click()
    expect(line(page, key["ex-lamp-one.mp3"])).to_have_attribute("aria-current", "true")
    expect(main).to_have_class("row conv open")
    one_panel(page)

    # The choice is in the address and keeps the search. A new visit shows the same.
    switch = page.get_by_role("group", name="What to list")
    expect(switch.get_by_role("button", name="Conversations")).to_have_attribute(
        "aria-pressed", "true"
    )
    switch.get_by_role("button", name="Calls").click()
    expect(count(page)).to_have_text("1 item")
    assert shown(page) == [three]
    assert "tab=calls" in page.url and "q=lantern" in page.url
    page.reload()
    expect(count(page)).to_have_text("1 item")
    page.get_by_role("group", name="What to list").get_by_role(
        "button", name="Conversations"
    ).click()
    expect(count(page)).to_have_text("1 conversation")
    assert "tab=" not in page.url


def one_panel(page: Page) -> None:
    """The item's facts and its conversation are one panel under one heading."""
    panel = page.locator("#panel")
    expect(panel.locator("h2")).to_have_count(1)
    expect(panel.locator("h2")).to_have_text(f"EX-301 to {calls.GROUP}")
    expect(panel.locator("h3").first).to_have_text("Conversation")
    expect(panel.get_by_role("heading", name="This call")).to_be_visible()
    expect(panel.get_by_text("Item", exact=True)).to_have_count(0)


def follow_words(viewer: Viewer) -> None:
    """Run the minute job now, then finish the summaries it invalidated."""

    async def follow() -> None:
        db = Database(viewer.pg.info.dsn, viewer.pg.info.dsn)
        await db.open()
        try:
            await search_items.transcripts(db)
        finally:
            await db.close()

    with ThreadPoolExecutor(1) as other:  # Playwright has an event loop in this thread
        other.submit(lambda: asyncio.run(follow())).result(60)
    catch_up(viewer)


def words_of_a_copy(page: Page, viewer: Viewer, key: dict[str, str]) -> None:
    """A search that finds a copy shows the words on that copy."""
    copy = key["ex-lamp-copy.mp3"]
    viewer.pg.execute(
        """INSERT INTO transcript(event_key,model,version,state,text,attempts,priority,settings,
            run_started,source,digest)
        VALUES(%s,'model-a','1','done','the copper kettle is on',1,1,'{}',now(),'example','example')""",
        (copy,),
    )

    catch_up(viewer)  # with the long conversation

    follow_words(viewer)
    visit(page, viewer, "#/calls?q=copper")
    expect(count(page)).to_have_text("1 conversation")
    expect(cards(page)).to_contain_text("First words: the copper kettle is on")
    expect(cards(page).locator("mark")).to_have_text("copper")
    rows(page).first.click()
    mine = line(page, copy)
    expect(mine).to_have_attribute("aria-current", "true")
    expect(mine).to_be_visible()
    expect(mine).to_contain_text("the copper kettle is on")
    expect(mine).to_contain_text("Copy: the same call, heard by EX-Receiver-2")

    # A selected copy needs the same warning as the preferred reception.
    viewer.pg.execute(
        """UPDATE radio.call c SET audio_seconds=0.06 FROM radio.event e
           WHERE e.id=c.event_id AND e.event_key=%s""",
        (copy,),
    )
    page.reload()
    expect(mine).to_contain_text("too short to trust")
    expect(mine).not_to_contain_text("copper kettle")

    # The minute job would otherwise change the Receptions panel between visits.
    follow_words(viewer)
    visit(page, viewer, "#/calls?q=copper")
    settled(page)
    expect(cards(page)).to_have_count(0)


def room_for_words(page: Page, viewer: Viewer) -> None:
    """With the panel open, the Play button is a picture with a name, and the title has two lines."""
    for tab in ("", "?tab=calls"):
        visit(page, viewer, f"#/calls{tab}")
        settled(page)
        play = page.get_by_role("button", name="Play conversation:").first
        expect(play.locator("span")).to_be_visible()
        rows(page).first.click()
        expect(page.locator("#panel h2")).to_be_visible()
        expect(play.locator("span")).to_be_hidden()
        expect(play).to_have_attribute("data-tip", "Play conversation")
        box = play.bounding_box()
        assert box and box["width"] < 50


def talk(page: Page) -> Locator:
    return page.get_by_role("list", name="Calls in time order")


def line(page: Page, key: str) -> Locator:
    return talk(page).locator(f"[data-call='{key}']")


def order(page: Page) -> list[str]:
    return talk(page).locator("[data-call]").evaluate_all("all => all.map(one => one.dataset.call)")


def status(page: Page) -> Locator:
    return page.get_by_role("region", name="Player").get_by_role("status")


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
    conversations(page, viewer, key)
    room_for_words(page, viewer)
    visit(page, viewer, "#/calls?tab=calls")
    settled(page)
    asked: list[str] = []
    page.on("request", lambda one: asked.append(one.url) if "/audio?" in one.url else None)
    three = key["ex-lamp-three.mp3"]

    page.get_by_role("button", name="Yesterday evening").click()
    expect(page.locator(".active")).to_contain_text("From")
    settled(page)
    evening(page, viewer, key)

    query = page.get_by_role("combobox", name="Search the calls", exact=True)
    query.fill("lantern")
    query.press("Enter")
    expect(count(page)).to_have_text("1 item")
    assert shown(page) == [three]
    page.get_by_role("button", name="Play conversation:").click()
    is_whole(page, key)
    has_edge(page, key)
    expect(status(page)).to_have_text("The end of the queue.", timeout=15_000)
    # In order, without the copy, and without the call that has no sound.
    heard = [one.split("/items/")[1].split("/")[0] for one in asked]
    assert list(dict.fromkeys(heard)) == [key[f"ex-lamp-{n}.mp3"] for n in ("one", "two", "three")]

    why = page.get_by_text("Why these calls are together")
    reason = page.locator(".conversation > details").filter(has=why)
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
    slot_and_status(page, viewer)
    a_long_one(page, viewer)
    other_tunings(page, viewer)
    words_of_a_copy(page, viewer, key)
    page.add_init_script(check_search.HOLD)
    if viewer.theme == "light":  # colours change nothing here, and it takes minutes
        left_and_back(page, viewer)
    play_while_it_loads(page, viewer)
    a_tag_for_all(page, viewer, key)
    a_sound_ends_with_its_page(page, viewer, key)
    a_dialog_ends_with_its_page(page, viewer)
    # Search has the same button.
    visit(page, viewer, "#/search?q=lantern")
    page.get_by_role("button", name="Play conversation:").click()
    expect(line(page, three)).to_be_visible()


def a_file_that_went(page: Page, viewer: Viewer, key: dict[str, str]) -> None:
    """The row still names a file. The page says what is wrong with that call, and plays the other."""
    early = key["ex-night-early.mp3"]
    page.get_by_role("button", name="Clear the queue and close the player").click()
    page.locator("#panel").get_by_role("button", name="Add to queue").click()
    # This viewer has no model, and these calls are analogue.
    expect(page.get_by_role("region", name="Player")).to_contain_text(
        "Cleaned sound is not available. Cleaning is not set up on this viewer."
    )
    assert viewer.audio
    (viewer.audio / "ex-night-early.mp3").unlink()
    viewer.expected.add(f"404 for /api/v1/items/{early}/audio")
    page.get_by_role("button", name="Play conversation", exact=True).click()
    expect(status(page)).to_have_text(
        "The end of the queue. 1 call could not be played.", timeout=15_000
    )
    expect(line(page, early).locator(".badge.bad")).to_be_visible()
    expect(talk(page).locator(".badge.bad")).to_have_count(1)


def a_player_takes_over(page: Page, key: dict[str, str]) -> None:
    """The next player needs only one event."""
    page.evaluate(
        """() => document.addEventListener('viewer:play', (event) => {
            event.stopImmediatePropagation(); event.preventDefault(); window.played = event.detail; }, { capture: true, once: true })"""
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


# What check_search.STATE says, with the lists to choose from and the panel. Not what is playing.
STATE = f"""() => {{
  const panel = document.querySelector('#panel');
  return {{
    ...({check_search.STATE})(),
    chosen: [...document.querySelectorAll('#view select')].map((one) => one.id + ' ' + one.value),
    picked: [...document.querySelectorAll('#view .pick input:checked')].map((one) => one.value),
    panel: panel.innerText,
    unfolded: [...panel.querySelectorAll('details')].map((one) => String(one.open)),
  }};
}}"""


def come_back(page: Page) -> None:
    page.evaluate("history.back()")
    expect(page.get_by_role("heading", name="Calls and conversations", level=1)).to_be_visible()


def left_and_back(page: Page, viewer: Viewer) -> None:
    """Leaving while any one request is open, and coming back, gives the page of who never left."""
    from tools.viewer.check_player import until  # check_player imports our call fixtures

    search = page.get_by_role("combobox", name="Search the calls", exact=True)
    status_ = page.get_by_role("combobox", name="Status", exact=True)
    more = page.get_by_role("button", name="Show more")
    problems = []

    def ask(text: str) -> None:
        search.fill(text)
        search.press("Enter")

    def both() -> None:
        search.fill("EX-301")
        status_.select_option("audio")

    def person(label: str, value: str) -> None:
        page.get_by_label(f"{label}, number or name").fill(value)
        page.get_by_label(f"{label}, number or name").press("Enter")

    def switch(name: str) -> None:
        page.get_by_role("group", name="What to list").get_by_role("button", name=name).click()

    def earlier() -> None:
        page.get_by_role("button", name="earlier calls").click()

    def why() -> None:
        page.get_by_text("Why these calls are together").click()
        search.fill("half a wo")

    every = [keys(viewer)[f"ex-long-{i}.mp3"] for i in range(451)]
    cards_, calls_, long = "#/calls", "#/calls?tab=calls", f"#/calls?item={every[225]}"
    # The address, what is done once the page is there, and the requests that are held.
    cases: dict[str, tuple[str, Callable[[], Any] | None, tuple[str, ...]]] = {
        "the first cards": (cards_, None, ("page",)),
        "the count of cards": (cards_, None, ("count",)),
        "the choices": (cards_, None, ("choices",)),
        "further cards": (cards_, more.click, ("page",)),
        "a filter": (cards_, lambda: status_.select_option("failed"), ("page",)),
        "words": (cards_, lambda: ask("lantern"), ("page",)),
        "words and a filter": (cards_, both, ("page",)),
        "the answer to a mistake": (cards_, lambda: ask('"wool'), ("page",)),
        "the switch to calls": (cards_, lambda: switch("Calls"), ("page",)),
        "a talkgroup by its name": (cards_, lambda: person("Talkgroup", calls.GROUP), ("choices",)),
        "a radio that is not there": (cards_, lambda: person("Radio", "EX-nobody"), ("choices",)),
        "text that was not sent": (cards_, lambda: search.fill("half a wo"), ()),
        "a chosen card": (cards_, lambda: cards(page).first.get_by_role("checkbox").check(), ()),
        "the first calls": (calls_, None, ("page",)),
        "the count of calls": (calls_, None, ("count",)),
        "further calls": (calls_, more.click, ("page",)),
        "the switch to cards": (calls_, lambda: switch("Conversations"), ("page",)),
        "the conversation": (long, None, ("panel",)),
        "a conversation from its card": (cards_, rows(page).first.click, ("panel",)),
        "earlier calls": (long, earlier, ("panel",)),
        "the reason, and text that was not sent": (long, why, ()),
    }
    wrong = {
        f"400 for /api/v1/{name}" for name in ("search", "calls/conversations")
    } - viewer.expected
    viewer.expected.update(wrong)

    def start(address: str, held: tuple[str, ...]) -> None:
        check_search.land(page, viewer)
        page.evaluate(check_search.HOLD_THESE, held)
        page.evaluate("(to) => { location.hash = to; }", address)
        expect(page.get_by_role("heading", name="Calls and conversations")).to_be_visible()

    def ready(address: str) -> None:
        settled(page)
        expect(page.get_by_role("group", name="Type")).to_be_visible()
        if address == long:
            expect(line(page, every[225])).to_be_visible()
        page.evaluate(check_search.QUIET)

    def same(case: str, wanted: dict[str, Any]) -> None:
        page.evaluate(check_search.QUIET)
        try:
            until(
                page,
                f"wanted => JSON.stringify(({STATE})()) === JSON.stringify(wanted)",
                timeout=20,
                arg=wanted,
            )
            return
        except AssertionError:
            found = page.evaluate(STATE)
        other = []
        for name in (name for name in wanted if found[name] != wanted[name]):
            old, new = (
                one.splitlines() if isinstance(one, str) else [str(part) for part in one]
                for one in (wanted[name], found[name])
            )
            other.append(
                f"{name}: more {sorted({*new} - {*old})}, missing {sorted({*old} - {*new})}"
            )
        problems.append(f"{case}: {'; '.join(other)}")

    # Receptions reports progress across all recordings. Wait before opening any panel:
    # each visit keeps the status it read, even after the worker has finished.
    until(
        page,
        """async key => {
            const reply = await fetch(`/api/v1/items/${key}/receptions`);
            return (await reply.json()).loading === false;
        }""",
        timeout=30,
        arg=every[225],
    )
    for name, (address, act, held) in cases.items():
        start(address, ())
        ready(address)
        if act:
            before = page.evaluate(STATE)
            act()
            wait_for(
                page, lambda old=before: page.evaluate(STATE) != old, f"{name}: nothing changed"
            )
        if address == long or "panel" in held:
            until(
                page,
                """key => !!document.querySelector('#panel [aria-label="Compare receptions"]')
                    && !!document.querySelector(key ? `#panel [data-call='${key}']` : '#panel [data-call]')""",
                timeout=20,
                arg=every[0] if act is earlier else None,
            )
        page.evaluate(check_search.QUIET)
        never_left = page.evaluate(STATE)
        for times, answered in ((1, "away"), (1, "back"), (2, "back")):
            start(address, () if act else held)
            if act:
                ready(address)
                page.evaluate(check_search.HOLD_THESE, held)
                act()
            for one in held:
                wait_for(
                    page, lambda one=one: page.evaluate("(n) => window.open_[n]", one) > 0, one
                )
            page.evaluate(check_search.QUIET)
            for _ in range(times):
                check_search.leave(page)
                if answered == "away":
                    page.evaluate("window.letGo('go')")
                    page.evaluate(check_search.QUIET)
                    if not page.url.endswith(check_search.NOWHERE):
                        problems.append(f"{name}: it changed the address of the next screen")
                        break
                come_back(page)
                page.evaluate(check_search.QUIET)
            page.evaluate("window.letGo('go')")
            same(f"{name}, left {times}, answered when {answered}", never_left)

    # Back from a search by words and filter shows the page before, in its boxes too.
    start(cards_, ())
    ready(cards_)
    before = page.evaluate(STATE)
    both()
    expect(page).to_have_url(re.compile("field.status=audio"))
    settled(page)
    page.evaluate("history.back()")
    expect(page).not_to_have_url(re.compile("field.status=audio"))
    same("Back from words and a filter", before)
    assert not problems, f"{len(problems)} problems:\n" + "\n".join(one[:900] for one in problems)
    viewer.expected.difference_update(wrong)


def play_while_it_loads(page: Page, viewer: Viewer) -> None:
    """Play works at once, also when the conversation was opened before and is still on its way."""
    visit(page, viewer, "#/calls?q=lantern")
    settled(page)
    page.evaluate(check_search.HOLD_THESE, ["panel"])
    page.locator("#view .rows [data-open]").first.click()
    wait_for(page, lambda: page.evaluate("window.open_.panel") > 0, "nothing was asked for")
    page.get_by_role("button", name="Play conversation:").click()
    page.evaluate("window.letGo('go')")
    expect(status(page)).to_have_text("The end of the queue.", timeout=15_000)


def a_tag_for_all(page: Page, viewer: Viewer, key: dict[str, str]) -> None:
    """Every match is every call of the conversations in the list, not only those with the word."""
    visit(page, viewer, "#/calls?q=lantern")
    settled(page)
    expect(cards(page)).to_have_count(1)
    copies = "SELECT call FROM conversation_members WHERE copy_of IS NOT NULL"
    [(wanted,)] = viewer.pg.execute(
        f"""SELECT count(*) FROM conversation_members m JOIN event e ON e.id=m.call
        WHERE m.call NOT IN ({copies}) AND m.conversation=(SELECT conversation
            FROM conversation_members n JOIN event f ON f.id=n.call WHERE f.event_key=%s)""",
        (key["ex-lamp-three.mp3"],),
    )
    assert wanted > 1
    page.get_by_role("button", name="Tag all matches").click()
    dialog = page.get_by_role("dialog", name=f"Tag {wanted} items", exact=True)
    expect(dialog).to_be_visible()
    page.keyboard.press("Escape")
    expect(dialog).to_have_count(0)


def a_sound_ends_with_its_page(page: Page, viewer: Viewer, key: dict[str, str]) -> None:
    """The panel's own sound stops with it, also before all calls are loaded. Coming back does not start it.

    The panel plays by itself only without the player of the whole page, whose sound goes on.
    """
    visit(page, viewer, f"#/calls?item={key['ex-lamp-three.mp3']}")
    expect(line(page, key["ex-lamp-three.mp3"])).to_be_visible()
    page.evaluate(
        "window.sounds = []; document.addEventListener('play', (event) => window.sounds.push(event.target), true)"
    )
    page.evaluate(
        "document.addEventListener('viewer:play', (event) => event.stopImmediatePropagation(), { capture: true, once: true })"
    )
    page.get_by_role("button", name="Play conversation", exact=True).click()
    wait_for(page, lambda: page.evaluate("window.sounds.length") > 0, "no sound")
    check_search.leave(page)
    number = page.evaluate("window.sounds.length")
    assert page.evaluate("window.sounds.every((one) => one.paused)")
    come_back(page)
    expect(line(page, key["ex-lamp-three.mp3"])).to_be_visible()
    page.wait_for_timeout(1000)
    assert page.evaluate("window.sounds.length") == number
    # The player of the whole page goes on.
    page.get_by_role("button", name="Play conversation", exact=True).click()
    wait_for(page, lambda: page.evaluate("window.sounds.length") > number, "no sound")
    check_search.leave(page)
    assert not page.evaluate("window.sounds.at(-1).paused")
    come_back(page)
    page.get_by_role("button", name="Clear the queue and close the player").click()
    # The long one loads the rest first, and the reader leaves meanwhile.
    middle = keys(viewer)["ex-long-225.mp3"]
    visit(page, viewer, f"#/calls?item={middle}")
    expect(line(page, middle)).to_be_visible()
    page.evaluate(
        "window.played = 0; document.addEventListener('viewer:play', () => { window.played++; })"
    )
    page.evaluate(check_search.HOLD_THESE, ["panel"])
    page.get_by_role("button", name="Play conversation", exact=True).click()
    wait_for(page, lambda: page.evaluate("window.open_.panel") > 0, "nothing was asked for")
    check_search.leave(page)
    page.evaluate("window.letGo('go')")
    come_back(page)
    expect(line(page, middle)).to_be_visible()
    page.evaluate(check_search.QUIET)
    assert page.evaluate("window.played") == 0


def a_dialog_ends_with_its_page(page: Page, viewer: Viewer) -> None:
    """It would act on the page under it, from another one. Every way to another screen closes it."""
    dialog = page.get_by_role("dialog")
    for screen, title in (("calls", "Calls and conversations"), ("search", "Search")):
        check_search.land(page, viewer)
        page.evaluate(f"location.hash = '#/{screen}'")
        opener = page.get_by_role("button", name="Choose a time range")
        here = page.get_by_role("heading", name=title, level=1)
        next_ = check_search.nowhere(page)
        for way, back in (
            ("history.back()", "history.forward()"),
            (f"location.hash = '{check_search.NOWHERE}'", "history.back()"),
        ):
            opener.click()
            expect(dialog).to_be_visible()
            page.evaluate(way)
            expect(next_).to_be_visible()
            expect(dialog).to_have_count(0)
            page.evaluate(back)
            expect(here).to_be_visible()
            expect(dialog).to_have_count(0)
            expect(opener).to_be_focused()
        # The same screen with other filters is another page too.
        opener.click()
        expect(dialog).to_be_visible()
        page.evaluate(f"location.hash = '#/{screen}?q=lantern'")
        expect(page.locator(".active")).to_contain_text("lantern")
        expect(dialog).to_have_count(0)


def a_long_one(page: Page, viewer: Viewer) -> None:
    """A conversation that comes in parts. To play it loads all of it, also after a new grouping."""
    load(viewer, calls.long())
    every = [keys(viewer)[f"ex-long-{i}.mp3"] for i in range(450)]
    visit(page, viewer, f"#/calls?item={every[225]}")
    expect(line(page, every[225])).to_have_attribute("aria-current", "true")
    # The start of the whole conversation, not of the part that is loaded.
    expect(page.locator(".conversation > p", has_text="Began")).to_contain_text("21:00:10")
    first = order(page)
    assert every[225] in first and len(first) < 450
    page.get_by_role("button", name="earlier calls").click()
    expect(line(page, every[0])).to_be_attached()
    assert order(page) == every[: len(order(page))]
    load(viewer, calls.long(451, first=6))
    every.insert(0, keys(viewer)["ex-long-0.mp3"])
    page.evaluate(
        """() => document.addEventListener('viewer:play', (event) => {
            event.stopImmediatePropagation(); event.preventDefault(); window.played = event.detail; }, { capture: true, once: true })"""
    )
    page.get_by_role("button", name="Play conversation", exact=True).click()
    expect(line(page, every[0])).to_be_attached()
    expect(line(page, every[-1])).to_be_attached()
    assert [one["key"] for one in page.evaluate("window.played")["calls"]] == every
    assert order(page) == every


def other_tunings(page: Page, viewer: Viewer) -> None:
    """The lead keeps its words and shows a supported alternative beside them."""
    load(viewer, calls.tuned())
    key = keys(viewer)
    calls.tuned_words(viewer.pg, key)
    visit(page, viewer, f"#/calls?item={key['ex-tuned-first-400.mp3']}")
    copy = line(page, key["ex-tuned-first-900.mp3"])
    expect(copy).to_contain_text("Copy: the same call, tuned to 451.1009 MHz")
    lead = line(page, key["ex-tuned-first-400.mp3"])
    expect(lead).to_contain_text("Polish the bell.")
    expect(lead).to_contain_text(re.compile("polish the bowl", re.IGNORECASE))
    expect(lead).to_contain_text("2 of 3 tunings")
    expect(line(page, key["ex-tuned-second-400.mp3"])).not_to_contain_text("sail")


def secret(page: Page, viewer: Viewer, key: dict[str, str]) -> None:
    """An encrypted call is listed. It has details, and nothing to play or read."""
    visit(page, viewer, "#/calls?tab=calls&field.status=encrypted-skip&from=2025-07-10T00:00Z")
    settled(page)
    assert shown(page) == [key["encrypted-skip"]]
    expect(page.get_by_role("button", name="Play conversation:")).to_have_count(0)
    rows(page).first.click()
    mine = line(page, key["encrypted-skip"])
    expect(mine).to_contain_text("Encrypted, details only")
    expect(mine).to_contain_text("EX-303")
    panel = page.locator("#panel")
    expect(panel.get_by_text("Encrypted, not decoded", exact=True)).to_be_visible()
    assert "encrypted-skip" not in panel.inner_text()
    panel.locator("summary", has_text="Technical detail").first.click()
    expect(panel.get_by_text("encrypted-skip", exact=True).first).to_be_visible()
    expect(page.locator("#panel dl > div", has_text="Colour code")).to_contain_text("5")
    expect(page.locator(".conversation").get_by_role("button", name="Play")).to_have_count(0)
    expect(page.locator(".conversation .said")).to_have_count(0)


def filters(page: Page, viewer: Viewer) -> None:
    visit(page, viewer, "#/calls?tab=calls")
    settled(page)
    all_calls = stored(viewer, CALL)
    expect(count(page)).to_have_text(f"{len(all_calls)} items")
    expect(page.get_by_role("combobox", name="Status", exact=True)).to_be_visible()
    side = page.get_by_role("group", name="Filters", exact=True)
    assert side.count() == 1, "Calls must expose one group named Filters"

    def expects(where: str) -> None:
        inside = stored(viewer, f"{CALL} AND {where}")
        assert 0 < len(inside) < len(all_calls), where
        expect(count(page)).to_have_text(f"{len(inside)} item{'s' if len(inside) > 1 else ''}")
        assert shown(page) == inside[:50], where
        page.get_by_role("button", name="Clear all").click()
        expect(page.locator(".active")).to_be_hidden()
        expect(count(page)).to_have_text(f"{len(all_calls)} items")

    for label, value, where in (
        ("Status", "failed", IN_CALLS.format("c.status='failed'")),
        ("Slot", "2", IN_CALLS.format("c.slot=2")),
        ("Colour code", "3", IN_CALLS.format("c.colour=3")),
        ("Protection", "encrypted", "e.encrypted"),
        ("Protection", "clear", "NOT e.encrypted"),
    ):
        side.get_by_role("combobox", name=label, exact=True).select_option(value)
        expects(where)
    side.get_by_label("Has sound").check()
    expects(IN_CALLS.format("c.mp3 IS NOT NULL"))
    side.get_by_label("Length from, in seconds").fill("8")
    side.get_by_label("Length below, in seconds").fill("9")
    side.get_by_label("Length below, in seconds").press("Enter")
    expects("e.seconds>=8 AND e.seconds<9")
    side.get_by_label("From, in MHz").fill("451")
    upper = side.get_by_label("Below, in MHz")
    upper.fill("451")
    upper.press("Enter")
    expect(page).to_have_url(re.compile(r"freq=451000000(&|$)"))
    page.get_by_role("link", name="Open in Search").click()
    expect(page.get_by_role("heading", name="Search", level=1)).to_be_visible()
    expect(page.get_by_label("From, in MHz")).to_have_value("451")
    expect(page.get_by_label("Below, in MHz")).to_have_value("451")
    page.go_back()
    page.reload()
    # Editing only the upper edge must keep the channel as the lower edge.
    upper.fill("451.025")
    upper.press("Enter")
    expect(page).to_have_url(re.compile(r"freq=451000000\.\.451025000"))
    page.reload()
    expect(upper).to_have_value("451.025")
    expects("e.freq_hz>=451000000 AND e.freq_hz<451025000")
    for label, value in (("Talkgroup", calls.GROUP), ("Radio", "EX-303")):
        field = side.get_by_label(f"{label}, number or name")
        field.fill(value)
        field.press("Enter")
        expect(page).to_have_url(re.compile("id="))
        expect(field).to_have_value(value)
        expects(check_search.of(value))
    radio = side.get_by_label("Radio, number or name")
    # Clearing a radio restores the rest of the talkgroup, including the other speaker.
    group = side.get_by_label("Talkgroup, number or name")
    group.fill(calls.GROUP)
    group.press("Enter")
    expect(page).to_have_url(re.compile("dmr-group"))
    radio.fill("EX-301")
    radio.press("Enter")
    expect(count(page)).to_have_text("2 items")
    radio.fill("")
    radio.press("Enter")
    expects(check_search.of(calls.GROUP))
    radio.fill("EX-101")
    radio.press("Enter")
    expect(side.get_by_role("button", name="EX-101 on DMR")).to_be_visible()
    side.get_by_role("button", name="EX-101 on NXDN").click()
    expect(page).to_have_url(re.compile("nxdn-radio"))
    page.reload()
    expect(radio).to_have_value("EX-101")
    expects(check_search.of("EX-101", "nxdn-radio"))
    radio.fill("EX-nobody")
    radio.press("Enter")
    problem = radio.locator("xpath=ancestor::form[1]").get_by_role("alert")
    expect(problem).to_contain_text("No call has a radio called EX-nobody")
    expect(problem).to_be_visible()
    # Two together, and a mistake that keeps the results.
    side.get_by_role("combobox", name="Slot", exact=True).select_option("1")
    side.get_by_role("combobox", name="Status", exact=True).select_option("audio")
    expects(IN_CALLS.format("c.slot=1 AND c.status='audio'"))
    viewer.expected.add("400 for /api/v1/search")
    query = page.get_by_role("combobox", name="Search the calls", exact=True)
    query.fill('"not closed')
    query.press("Enter")
    expect(page.locator("#q-problem")).to_have_text("This quote is not closed.")
    expect(page.locator("#q-problem")).to_be_visible()
    expect(rows(page).first).to_be_visible()


def slot_and_status(page: Page, viewer: Viewer) -> None:
    check_search.a_change_right_after_another(
        page, viewer, "#/calls?tab=calls", ["c-field.slot", "1"], ["c-field.status", "audio"],
        f"{CALL} AND {IN_CALLS.format("c.slot=1 AND c.status='audio'")}",
    )  # fmt: skip


def keyboard(page: Page, viewer: Viewer) -> None:
    key = begin(page, viewer)
    switch = page.get_by_role("group", name="What to list")
    viewer.tab_to(page, switch.get_by_role("button", name="Calls"))
    page.keyboard.press("Enter")
    expect(page).to_have_url(re.compile("tab=calls"))  # it asks first, like every change
    settled(page)
    viewer.tab_to(page, page.get_by_role("button", name="Yesterday evening"))
    page.keyboard.press("Enter")
    expect(page.locator(".active")).to_contain_text("From")
    settled(page)
    evening(page, viewer, key)
    viewer.tab_to(page, page.get_by_role("combobox", name="Search the calls", exact=True))
    page.keyboard.type("lantern")
    page.keyboard.press("Enter")
    expect(count(page)).to_have_text("1 item")
    viewer.tab_to(page, page.get_by_role("button", name="Play conversation:"))
    page.keyboard.press("Enter")
    is_whole(page, key)
    has_edge(page, key)
    expect(status(page)).to_have_text("The end of the queue.", timeout=15_000)
    why = page.get_by_text("Why these calls are together")
    viewer.tab_to(page, why)
    page.keyboard.press("Enter")
    expect(page.locator(".conversation > details").filter(has=why)).to_contain_text(
        "They are calls to one talkgroup"
    )
    four = line(page, key["audio"]).get_by_role("button", name="EX-302", exact=True)
    viewer.tab_to(page, four, most=300)  # round the whole page, with its player
    page.keyboard.press("Enter")
    expect(line(page, key["audio"])).to_have_attribute("aria-current", "true")
