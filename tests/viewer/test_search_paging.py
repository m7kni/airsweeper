"""Lists that go on over many requests, while the data changes. All rows are invented."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest

from airsweeper.viewer import paging
from airsweeper.viewer.query import Filter, parse, search, walk
from tests.viewer import data
from tests.viewer.test_edits import World, change
from tests.viewer.test_refresh import catch_up, follow_edits, load, remove
from tests.viewer.test_search import (
    CASES,
    EDGE,
    HOUR,
    NOON,
    Item,
    ask,
    client,
    every_item,
    everything,
    expected,
    items,
    places,
    total,
    world,
)

__all__ = ["client", "items", "world"]


def late(name: str, *texts: str, hours: int = 1) -> data.Recording:
    made = data.Recording(name, "EX-Receiver-3", NOON - hours * HOUR, EDGE)
    for i, text in enumerate(texts):
        made.heard("example", 5 + i, decoded={"text": text})
    return made


@pytest.fixture
def small_steps(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every table is then read in many steps, as it is at full size."""
    for name, value in (("_LEAST", 2), ("_FIRST", 3), ("_MOST", 5)):
        monkeypatch.setattr(walk, name, value)


def pages(client: Any, limit: int, **params: Any) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    after: dict[str, Any] = {}
    while True:
        page = ask(client, limit=limit, **params, **after)
        found.append(page)
        if not page["after"]:
            return found
        assert page["items"] or page["searched_back_to"]
        after = {"after": page["after"]}


@pytest.mark.parametrize("name", CASES)
def test_small_pages_are_the_whole_list(
    world: World, client: Any, small_steps: None, name: str
) -> None:
    given, fits = CASES[name]
    wanted = expected(every_item(world), given, fits)
    limit = max(3, len(wanted) // 12)
    found = [row for page in pages(client, limit, filter=given) for row in page["items"]]
    assert places(found) == wanted
    assert total(client, filter=given)["count"] == len(wanted)


@pytest.mark.parametrize("q", ["", "routine:yes", "kettle", "id:EX-TG7", "id:EX-TG7 routine:yes"])
def test_the_list_holds_still_while_items_arrive(world: World, client: Any, q: str) -> None:
    before = places(everything(client, q=q))
    first = ask(client, q=q, limit=5)
    made = late("arrived", "a new kettle", "another kettle")
    for i in range(2):
        source = {"source": "EX-101", "talkgroup": "EX-TG7", "group": True}
        made.heard("dmr", 50 + i, decoded={"text": f"kettle {i}", **source})
    load(world, made)
    try:
        catch_up(world)
        found, after = first["items"], first["after"]
        while after:
            page = ask(client, q=q, limit=100, after=after)
            found, after = found + page["items"], page["after"]
        assert places(found) == before
        arrived = ask(client, "/arrivals", q=q, marker=first["marker"])
        assert arrived == {"count": 2 if "id:" in q else 4, "state": "exact"}
        assert len(everything(client, q=q)) == len(before) + arrived["count"]
    finally:
        remove(world, made.name)
        catch_up(world)


@pytest.mark.parametrize(
    "q", ["", "routine:yes", "type:dmr", "dmr-radio::EX-101", "id:EX-TG7 routine:yes", "kettle"]
)
def test_a_count_is_of_the_list_on_the_page(
    world: World, client: Any, monkeypatch: pytest.MonkeyPatch, q: str
) -> None:
    """Items that arrive after the first page are in no number about that page."""
    count = lambda **more: (total(client, q=q, **more), total(client, q=q, routine="", **more))
    listed = len(everything(client, q=q))
    marker = ask(client, q=q, limit=5)["marker"]
    before = count()
    assert before[0] == {"count": listed, "state": "exact", "after": None}
    names = ("before-the-count", "before-the-action")
    try:
        for name in names:
            made = late(name, "a new kettle")
            source = {"source": "EX-101", "talkgroup": "EX-TG7", "group": True}
            made.heard("dmr", 50, decoded={"text": "kettle", **source})
            made.heard("dmr", 60, decoded={"type": "registration", **source})
            load(world, made)
            catch_up(world)
            assert count(marker=marker) == before
            assert count() != before
        frozen = client.post("/api/v1/search/freeze", json={"q": q, "marker": marker}).json()
        assert frozen["items"] == listed
        # So many arrived that their own number is not exact.
        monkeypatch.setattr(paging, "COUNTED", 0)
        assert count(marker=marker) == before
    finally:
        for name in names:
            remove(world, name)
        catch_up(world)


@pytest.mark.parametrize("read_again", [False, True])
def test_an_item_that_went_or_changed(world: World, client: Any, read_again: bool) -> None:
    """A search row can be older than its item for a moment, and must not show it then."""
    made = late("going", "kettle stays", "kettle goes", "kettle alone")
    load(world, made)
    try:
        catch_up(world)
        texts = lambda q, **more: [row["text"] for row in ask(client, q=q, **more)["items"]]
        there = "kettle receiver:EX-Receiver-3 to:2025-10-27T11:30Z"
        assert texts(there) == ["kettle alone", "kettle goes", "kettle stays"]
        first = ask(client, q=there, limit=1)
        load(world, late("going", "kettle stays", "a boat"), "2")
        if read_again:
            catch_up(world)
        # The words of the old load are never shown on the items of the new one.
        assert "kettle goes" not in texts(there)
        assert "kettle alone" not in texts(there)
        assert ask(client, q=there)["indexing"] is not read_again
        # The rest of an old list has nothing that was loaded after its first page.
        assert texts(there, after=first["after"]) == []
        assert texts("boat receiver:EX-Receiver-3") == (["a boat"] if read_again else [])
        remove(world, made.name)
        assert texts(there) == []
    finally:
        remove(world, made.name)
        catch_up(world)


def test_an_edit_is_found_at_once_and_after_an_undo(world: World, client: Any) -> None:
    row = ask(client, q="type:pocsag", limit=1)["items"][0]
    place = [{"key": row["key"], "recording": row["recording"]}]
    made = change(client, "tag", True, items=place, tag="fresh")
    assert places(ask(client, q="tag:fresh")["items"]) == places([row])  # before the worker ran
    follow_edits(world)
    assert places(ask(client, q="fresh")["items"]) == places([row])
    client.post(f"/api/v1/changes/{made['id']}/undo", json={})
    assert ask(client, q="tag:fresh")["items"] == []
    follow_edits(world)
    assert ask(client, q="fresh")["items"] == []


def test_a_name_is_found_at_once_and_an_old_one_is_not(world: World, client: Any) -> None:
    group = "dmr-group::EX-TG9"
    calls = places(ask(client, q=f"id:{group}")["items"])
    change(client, "name", "Harbour crew", subject=group)
    try:
        # Neither the search rows nor the worker's copy of the names know it yet.
        for q in ("harbour name:crew", 'name:"harbour crew"', "Harbour crew kind:call"):
            found = ask(client, q=q)["items"]
            assert places(found) == calls, q
            assert found[0]["matched"][0]["in"] == ["name"]
            names = {one["id"]: one["name"] for one in found[0]["identities"]}
            assert names[group] == "Harbour crew"
        [shown] = ask(client, "/identities", q="harbour")["identities"]
        assert shown["name"] == "Harbour crew"
        follow_edits(world)
        change(client, "name", "Mill crew", subject=group, was="Harbour crew")
        assert ask(client, q="name:harbour")["items"] == []
        assert places(ask(client, q="name:mill")["items"]) == calls
    finally:
        change(client, "name", None, subject=group, was="Mill crew")
        follow_edits(world)


def frozen(client: Any, given: dict[str, Any]) -> int:
    reply = client.post("/api/v1/search/freeze", json={"filter": given})
    assert reply.status_code in (200, 201), reply.text
    return reply.json()["items"]


# What the owner can write, a value and a later one. Each has a word that is nowhere else.
WRITTEN = {
    "name": ("Windmill crew", "Walnut crew"),
    "tag": ("windmill", "walnut"),
    "note": ("near the windmill", "near the walnut"),
    "correction": ("windmill master", {"text": ["walnut master"]}),
}
# The same word, and one with two letters that changed places.
ASKED = {"exact": ("windmill", "walnut"), "fuzzy": ("windmlil", "walntu")}


class Owner:
    """Writes one kind of edit, and says what a search for a word finds in it."""

    def __init__(self, client: Any, kind: str, mode: str) -> None:
        self.client, self.kind, self.mode = client, kind, mode
        q = "id:dmr-group::EX-TG9" if kind == "name" else "type:pocsag kind:message"
        rows = ask(client, q=q, limit=200)["items"]
        self.rows = rows if kind == "name" else rows[:1]
        self.now: Any = None

    def write(self, value: Any) -> None:
        items = [{"key": row["key"], "recording": row["recording"]} for row in self.rows]
        if self.kind == "tag":
            for name, there in ((self.now, None), (value, True)):
                if name:
                    change(self.client, "tag", there, items=items, tag=name)
        elif self.kind == "name":
            change(self.client, "name", value, subject="dmr-group::EX-TG9", was=self.now)
        else:
            more: dict[str, Any] = {"subject": "text"} if self.kind == "correction" else {}
            change(self.client, self.kind, value, items=items, was=self.now, **more)
        self.now = value

    def check(self, word: str, *, there: bool) -> None:
        """Pages, places, counts and frozen lists must all say the same."""
        for place in ({}, {"place": self.kind}):
            given = {"words": [{"text": word, **place}], "mode": self.mode}
            found = everything(self.client, filter=given)
            assert places(found) == (places(self.rows) if there else []), given
            assert all(row["matched"][0]["in"] == [self.kind] for row in found), given
            assert total(self.client, filter=given)["count"] == len(found), given
            assert frozen(self.client, given) == len(found), given


@pytest.fixture(params=[(kind, mode) for kind in WRITTEN for mode in ASKED], ids="-".join)
def owner(world: World, client: Any, request: pytest.FixtureRequest) -> Iterator[Owner]:
    made = Owner(client, *request.param)
    yield made
    if made.now:
        made.write(None)
    follow_edits(world)


def test_what_the_owner_just_wrote_is_found(owner: Owner) -> None:
    owner.write(WRITTEN[owner.kind][0])
    owner.check(ASKED[owner.mode][0], there=True)


def test_what_the_owner_changed_is_not_found_by_the_old_word(world: World, owner: Owner) -> None:
    (old, new), (was, now) = WRITTEN[owner.kind], ASKED[owner.mode]
    owner.write(old)
    follow_edits(world)  # the search rows know the old one, and the worker does not look again
    owner.check(was, there=True)
    owner.write(new)
    owner.check(was, there=False)
    owner.check(now, there=True)


def test_what_the_owner_removed_is_not_found(world: World, owner: Owner) -> None:
    owner.write(WRITTEN[owner.kind][0])
    follow_edits(world)
    owner.write(None)
    owner.check(ASKED[owner.mode][0], there=False)


@pytest.mark.parametrize("mode", ASKED)
def test_words_in_the_text_and_in_a_new_edit(
    world: World, client: Any, small_steps: None, mode: str
) -> None:
    """Each word can be in another place, and one of the places is newer than the search rows."""
    rows = ask(client, q="text:kettle", limit=200)["items"]
    items = [{"key": row["key"], "recording": row["recording"]} for row in rows[::3]]
    change(client, "note", "near the windmill", items=items)
    try:
        given = parse(f"kettle {ASKED[mode][0]}")[0].json() | {"mode": mode}
        found = [row for page in pages(client, 3, filter=given) for row in page["items"]]
        assert places(found) == places(rows[::3])
        assert all(row["matched"][0]["in"] == ["text"] for row in found)
        assert all(row["matched"][1]["in"] == ["note"] for row in found)
        assert total(client, filter=given)["count"] == len(items)
    finally:
        change(client, "note", None, items=items, was="near the windmill")
        follow_edits(world)


@pytest.mark.parametrize(
    "mode,text",
    [
        *(
            ("exact", one)
            for one in ("EX-10", "EX 10", "10 calls", "CALLS", "ex.10", "version 1.5")
        ),
        *(("fuzzy", one) for one in ("kettel", "kettles", "kettl", "clals", "verson", "capitasl")),
    ],
)
def test_a_note_is_searched_like_the_text(
    world: World, client: Any, items: list[Item], mode: str, text: str
) -> None:
    """The word index looks through the text, and match.py through a note. Both must agree."""
    [holder] = ask(client, q="type:pocsag kind:message", limit=1)["items"]
    holder = {"key": holder["key"], "recording": holder["recording"]}
    texts = {
        one.said["text"][0]: one
        for one in items
        if one.values["receiver"] == "EX-Receiver-3" and "text" in one.said
    }
    given = lambda place: {"words": [{"text": text, "place": place}], "mode": mode}
    by_text = set(places(everything(client, filter=given("text"))))
    before: str | None = None
    found = {True: 0, False: 0}
    for said, item in texts.items():
        change(client, "note", said, items=[holder], was=before)
        before = said
        there = (item.key, item.recording.hex) in by_text
        assert bool(ask(client, filter=given("note"))["items"]) == there, said
        found[there] += 1
    change(client, "note", None, items=[holder], was=before)
    follow_edits(world)
    assert found[True] and found[False]


def test_a_routine_frame_with_a_new_edit_is_found_by_its_identity(
    world: World, client: Any
) -> None:
    q = "id:dmr-radio::EX-101"
    before = places(everything(client, q=q))
    row = next(
        row
        for row in everything(client, q=f"{q} routine:yes")
        if row["kind"] == "frame" and places([row])[0] not in before
    )
    items = [{"key": row["key"], "recording": row["recording"]}]
    change(client, "favourite", True, items=items)
    try:
        assert set(places(everything(client, q=q))) == {*before, *places([row])}
        assert total(client, q=q)["count"] == frozen(client, parse(q)[0].json()) == len(before) + 1
    finally:
        change(client, "favourite", None, items=items)
        follow_edits(world)


def test_edited_items_keep_their_order_when_a_start_is_corrected(
    world: World, client: Any, small_steps: None
) -> None:
    """The time that is kept with an edit is then older than the item's own."""
    rows = ask(client, q="text:kettle", limit=9)["items"]
    items = [{"key": one["key"], "recording": one["recording"]} for one in rows]
    change(client, "tag", True, items=items, tag="windmill")
    world.pg.execute(
        "UPDATE viewer.item SET event=0,t=t+(id%%3-1)*interval '3 days' WHERE key=ANY(%s)",
        ([one["key"] for one in rows],),
    )
    try:
        for q in ("tag:windmill", "windmill"):
            found = [one for page in pages(client, 2, q=q) for one in places(page["items"])]
            assert found == places(rows), q
    finally:
        change(client, "tag", None, items=items, tag="windmill")
        follow_edits(world)


def test_a_place_belongs_to_one_search(client: Any) -> None:
    after = ask(client, q="kettle", limit=2)["after"]
    ask(client, q="kettle", limit=5, after=after)
    ask(client, q=" kettle  ", limit=5, after=after)  # the same filter
    for path, params in (
        ("", {"q": "boat"}),
        ("", {"q": "kettle routine:yes"}),
        ("", {"q": "kettle", "mode": "fuzzy"}),
        ("/count", {"q": "kettle"}),
    ):
        error = ask(client, path, status=409, after=after, **params)["error"]
        assert error["code"] == "other_search"
    changed = after.replace(".0.", ".5.")
    assert changed != after
    ask(client, status=409, q="kettle", after=changed)
    ask(
        client,
        status=410,
        q="kettle",
        after="A" + after[1:] if after[0] != "A" else "B" + after[1:],
    )


@pytest.mark.parametrize("q", ["", "kettle", "id:EX-TG7 routine:yes", "has:note", "opcode:77"])
def test_an_unfinished_answer_goes_on(
    world: World, client: Any, monkeypatch: pytest.MonkeyPatch, q: str
) -> None:
    """The first request finds a busy database. What was found and how far it looked is still told."""
    given, _ = parse(q)
    plain, busy = walk._rows, [True]

    async def slow(conn: Any, query: str, values: dict[str, Any]) -> list[Any]:
        if busy and "_t" in values:
            await conn.execute("SELECT pg_sleep(30)")
        return await plain(conn, query, values)

    wanted = places(everything(client, q=q))
    monkeypatch.setattr(walk, "_rows", slow)

    async def go(conn: Any) -> list[dict[str, Any]]:
        found, after = [], None
        while True:
            page = await search.page(conn, given, after, 100, 0.2 if not found else 5)
            found.append(page)
            busy.clear()
            after = page["after"]
            if not after:
                return found

    found = world.run(go)
    first = found[0]
    assert (first["complete"], first["empty"], first["items"]) == (False, None, [])
    assert first["searched_back_to"]
    assert [place for page in found for place in places(page["items"])] == wanted


def test_the_states_of_a_count(
    world: World, client: Any, monkeypatch: pytest.MonkeyPatch, small_steps: None
) -> None:
    exact = total(client, q="kettle")["count"]

    class BusyClock(walk.Clock):
        @property
        def left(self) -> float:
            # Charge each request for 30 ms of setup without sleeping.
            return super().left - 0.03

    monkeypatch.setattr(search, "Clock", BusyClock)

    # Force a short first request only. Repeating it can leave too little
    # time to start even one step. Resume as the viewer does, via the API.
    async def start(conn: Any) -> dict[str, Any]:
        return await search.count(conn, parse("kettle")[0], seconds=0.07)

    states = [world.run(start)]
    assert states[0]["state"] == "working"
    assert states[0]["count"] == 0
    for _ in range(200):
        after = states[-1]["after"]
        assert after
        states.append(ask(client, "/count", q="kettle", after=after))
        if not states[-1]["after"]:
            break
        assert states[-1]["state"] == "working"
    else:
        raise AssertionError("count did not finish after slow setup")
    numbers = [one["count"] for one in states]
    assert numbers == sorted(numbers)
    assert (states[-1]["count"], states[-1]["state"]) == (exact, "exact")
    monkeypatch.setattr(search, "COUNTED", 10)
    assert total(client, q="kettle") == {"count": 10, "state": "at least", "after": None}
    # The loader's totals know this one, however many there are.
    assert total(client, q="type:pocsag")["count"] == data.EXPECTED["pager messages"]


@pytest.fixture
def twice(world: World) -> Iterator[None]:
    """The same items in two recordings, all at one moment."""
    names = ("copy-1", "copy-2")
    for name in names:
        made = data.Recording(name, "EX-Receiver-3", NOON - 5 * HOUR, EDGE)
        for i in range(9):
            source = {"source": "EX-T1", "text": f"tied {i}"}
            made.heard("dmr", 30, channel=i, decoded=source)
        load(world, made)
    catch_up(world)
    yield
    for name in names:
        remove(world, name)
    catch_up(world)


@pytest.mark.parametrize("q", ["tied", "id:EX-T1 routine:yes", "snr<99 from:2025-10-27T06:00Z", ""])
def test_items_at_one_moment(client: Any, twice: None, small_steps: None, q: str) -> None:
    span = "from:2025-10-27T06:59Z to:2025-10-27T07:01Z"
    text = q if "from:" in q else f"{q} {span}"
    if "snr" in q:
        text = f"kind:message {span}"
    found = [place for page in pages(client, 4, q=text) for place in places(page["items"])]
    assert len(found) == len(set(found)) == 18


def test_the_same_filter_everywhere() -> None:
    """The place is bound to what the filter means and not to how it was typed."""
    one, two = parse("kettle type:dmr")[0], parse("type:dmr   kettle")[0]
    assert one == two == Filter.read({"types": ["dmr"], "words": [{"text": "kettle"}]})
    assert paging.COUNTED == 10_000
