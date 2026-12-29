"""Automatic tags on invented old and new recordings, through the HTTP API and refresh."""

import asyncio
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID

import pytest
from starlette.testclient import TestClient

from airsweeper.viewer import refresh, rules
from airsweeper.viewer.refresh import rules as rule_step
from airsweeper.viewer.refresh import search_items
from tests.viewer import data
from tests.viewer.data import calls
from tests.viewer.test_edit_api import pair
from tests.viewer.test_edits import World, change, world
from tests.viewer.test_refresh import catch_up, load, on

pytest_plugins = ["tests.test_listen_search"]
__all__ = ["world"]

ROOT = "/api/v1/rules"
DRAFT = {
    "name": "Weather",
    "tag": "Review",
    "enabled": True,
    "search": {"q": "rain", "filter": {"kinds": ["message"]}},
}


def post(client: TestClient, path: str, draft: dict, status: int = 200) -> dict:
    reply = client.post(ROOT + path, json=draft)
    assert reply.status_code == status, reply.text
    return reply.json()


def save(client: TestClient, draft: dict) -> dict:
    checked = post(client, "/preview", draft)
    return post(client, "/save", draft | {"id": checked["rule"]["id"], "token": checked["token"]})


def test_remove_disabled_rule_keeps_history_and_other_sources(world: World) -> None:
    client = world.browser()
    keys = world.load("example", ("rain", 1))
    catch_up(world)
    change(client, "tag", True, keys["rain"], tag="Review")
    active = save(client, DRAFT)["rule"]
    url = f"{ROOT}/{active['id']}"

    def remove(version):
        return client.request("DELETE", url, json={"version": version})

    assert remove(active["version"]).status_code == 409, "Only a disabled rule may be removed"
    draft = DRAFT | {"id": active["id"], "version": active["version"], "enabled": False}
    off = save(client, draft)["rule"]
    assert remove(active["version"]).status_code == 409
    removed = remove(off["version"])
    assert removed.status_code == 200, removed.text
    assert client.get(ROOT).json()["rules"] == []
    assert world.tagged("Review") == ["rain"]
    post(client, "/preview", draft | {"version": 0}, 409)
    path = f"/api/v1/changes/{removed.json()['change']}/undo"
    assert client.post(path, json={}).status_code == 200
    assert client.get(ROOT).json()["rules"] == [off]


@pytest.mark.parametrize("enabled", [True, False])
def test_refresh_scan_leaves_loads_and_edits_free(world: World, monkeypatch, enabled) -> None:
    client = world.browser()
    draft = save(client, DRAFT | {"enabled": enabled})["rule"]
    world.load("new", ("rain", 1))
    catch_up(world)
    (uid,) = world.pg.execute("SELECT uid FROM radio.recording").fetchone()
    saved, plan = rules.saved, rules._plan
    scans = []

    def probe():
        # A separate transaction tries the exclusive loader lock and the edit lock.
        locks = world.pg.execute(
            "SELECT pg_try_advisory_xact_lock(119323301),pg_try_advisory_xact_lock(319000402)"
        ).fetchone()
        assert locks == (True, True), "rule scan blocked a load or edit"

    async def definitions(conn):
        result = await saved(conn)
        if not enabled:
            probe()
            scans.append(result[0]["id"])
        return result

    async def predicate(conn, rule, recording, resolved):
        query = await plan(conn, rule, recording, resolved)
        if resolved is None:
            probe()
            scans.append(rule["id"])
        return query

    async def run(conn):
        await rule_step.apply(conn, uid)
        if not enabled:
            probe()  # No stale slots to remove, so no write locks before commit either.

    monkeypatch.setattr(rules, "saved", definitions)
    monkeypatch.setattr(rules, "_plan", predicate)
    world.run(run)
    assert draft["id"] in scans
    assert world.tagged("Review") == (["rain"] if enabled else [])


def test_refresh_scan_discards_matches_after_a_concurrent_disable(
    world: World, monkeypatch
) -> None:
    client = world.browser()
    draft = save(client, DRAFT)["rule"]
    world.load("new", ("rain", 1))
    catch_up(world)
    (uid,) = world.pg.execute("SELECT uid FROM radio.recording").fetchone()
    assert world.tagged("Review") == ["rain"]
    plan = rules._plan
    changed = False

    async def disable(conn, rule, recording, resolved):
        nonlocal changed
        result = await plan(conn, rule, recording, resolved)
        if recording == uid and not changed:
            changed = True
            save(client, DRAFT | {"id": draft["id"], "version": 1, "enabled": False})
        return result

    monkeypatch.setattr(rules, "_plan", disable)
    with pytest.raises(refresh._Moved):
        world.run(lambda conn: rule_step.apply(conn, uid))
    world.run(lambda conn: rule_step.apply(conn, uid))
    assert changed and not world.tagged("Review")
    assert client.get(ROOT).json()["rules"][0]["enabled"] is False


def test_refresh_scan_follows_a_refusal_to_the_new_key(world: World) -> None:
    keys = world.load("first", ("rain", 1))
    catch_up(world)
    client = world.browser()
    rule = save(client, DRAFT)["rule"]
    item = pair(world, keys["rain"])
    tag = world.pg.execute("SELECT tag FROM viewer.item_tag").fetchone()[0]
    post(client, f"/{rule['id']}/exclude", {"item": item, "tag": str(tag), "version": 1})
    new = world.load("first", ("rain", 1.05), version="2")["rain"]
    catch_up(world)
    assert new != keys["rain"]
    assert not world.tagged("Review")
    assert world.pg.execute(
        "SELECT i.key FROM viewer.edit d JOIN viewer.item i ON i.id=d.item WHERE d.kind='veto'"
    ).fetchall() == [(new,)]


def test_refresh_scan_cleans_up_disabled_tags_on_returning_items(world: World) -> None:
    client = world.browser()
    world.load("first", ("rain", 1))
    catch_up(world)
    rule = save(client, DRAFT)["rule"]
    assert world.tagged("Review") == ["rain"]
    world.load("first", ("clear", 10), version="2")
    save(client, DRAFT | {"id": rule["id"], "version": 1, "enabled": False})
    world.load("first", ("rain", 1), version="3")
    assert world.tagged("Review") == ["rain"]
    catch_up(world)
    assert not world.tagged("Review")


def test_preview_groups_restored_slots_across_cursor_batches() -> None:
    # One public item with two earlier tag assignments. A fetch can end between them.
    event = ("a" * 64, UUID(int=1), "message", datetime(2025, 1, 1, tzinfo=UTC), 100000, True)
    rows = [
        (*event, str(UUID(int=n)), {"name": "One", "version": n}, False, False, False)
        for n in (1, 3)
    ]
    conn = MagicMock(execute=AsyncMock())
    cursor = conn.cursor.return_value.__aenter__.return_value
    cursor.execute = AsyncMock()
    cursor.fetchmany = AsyncMock(side_effect=[[rows[0]], [rows[1]], []])
    draft = {
        "id": str(UUID(int=7)),
        "name": "One",
        "version": 4,
        "tag": "Four",
        "enabled": True,
        "filter": {"kinds": ["message"]},
    }
    parts = asyncio.run(rules.evaluate(conn, draft, None))["lists"]
    assert parts["add"]["count"] == 1
    assert parts["remove"]["count"] == 1
    assert [item["key"] for item in parts["add"]["items"]] == [event[0]]


def test_frame_tag_write_updates_its_search_row() -> None:
    """A single worker write with only the PostgreSQL driver replaced."""
    rec = UUID(int=5)
    key = "ab" * 32
    event = (key, rec, "frame", datetime(2025, 1, 1, tzinfo=UTC), 100000, True)
    row = (*event, None, None, None, False, False)
    indexed = []

    async def execute(query, params=None):
        cursor = MagicMock(
            fetchone=AsyncMock(return_value=None), fetchall=AsyncMock(return_value=[])
        )
        if "INSERT INTO viewer.change_set" in query:
            cursor.fetchone.return_value = (1, UUID(int=1))
        elif "FROM pg_class c" in query:
            cursor.fetchone.return_value = (True,)
        elif "SELECT w.item,i.key,i.recording" in query:
            cursor.fetchall.return_value = [(7, key, rec, False, None, False)]
        elif "SELECT w.key,w.recording FROM unnest" in query:
            cursor.__aiter__.return_value = [(key, rec)]
        elif "SELECT DISTINCT ON (w.key,w.recording)" in query:
            cursor.__aiter__.return_value = [(key, rec, 7)]
        elif "SELECT id FROM viewer.tag" in query:
            cursor.fetchone.return_value = (UUID(int=2),)
        elif "SELECT 1 FROM viewer.tag WHERE id::text=" in query:
            # The store rechecks that the tag just resolved still exists.
            assert params == (str(UUID(int=2)),)
            cursor.fetchone.return_value = (1,)
        elif "INSERT INTO viewer.change(" in query:
            cursor.__aiter__.return_value = [(7,)]
        elif "INSERT INTO viewer_derived.search_item" in query:
            assert isinstance(params, dict)
            indexed.extend(zip(params["recordings"], params["uids"], strict=True))
        return cursor

    conn = MagicMock(execute=execute)
    cursor = conn.cursor.return_value.__aenter__.return_value
    cursor.execute = AsyncMock()
    cursor.fetchmany = AsyncMock(side_effect=[[row], []])
    seed = {
        "id": str(UUID(int=6)),
        "name": "Frames",
        "version": 1,
        "tag": "Seed",
        "enabled": True,
        "filter": {"kinds": ["frame"]},
    }
    asyncio.run(rules.evaluate(conn, seed, seed, save=True, recording=rec))
    assert len(indexed) == 1
    assert indexed == [(rec, UUID(hex=key[:32]))]


def test_newly_indexable_frame_settles_word_rules_before_refresh_finishes(world: World) -> None:
    client = world.browser()
    seed = DRAFT | {"name": "Seed frames", "tag": "Seed", "search": {"q": "kind:frame"}}
    saved = save(client, seed)["rule"]
    save(client, DRAFT | {"name": "Archive", "tag": "Filed", "search": {"q": "dmr"}})
    # Asking explicitly for frames bypasses the default routine-frame exclusion. A stale
    # search row must not let this reader supply the edit that makes itself eligible.
    save(client, DRAFT | {"name": "Protocol", "tag": "Matched", "search": {"q": "kind:frame dmr"}})
    recording = data.Recording(
        "word", "EX-Receiver", datetime(2025, 1, 1, tzinfo=UTC), data.TRUNKED
    )
    recording.heard("dmr", 1, decoded={"type": "control"})
    load(world, recording)
    catch_up(world)

    def tags():
        return [
            name for (name,) in world.pg.execute("SELECT name FROM viewer.item_tag ORDER BY name")
        ]

    def indexed():
        return world.pg.execute(
            "SELECT tags FROM viewer_derived.search_item WHERE kind='frame'"
        ).fetchall()

    def found():
        return client.get("/api/v1/search", params={"q": "dmr"}).json()["items"]

    expected = ["Filed", "Matched", "Seed"]
    assert tags() == expected
    assert indexed() == [(expected,)]
    assert [item["kind"] for item in found()] == ["frame"]
    history = client.get("/api/v1/changes").json()
    load(world, recording, "again")
    catch_up(world)
    assert tags() == expected
    assert indexed() == [(expected,)]
    assert client.get("/api/v1/changes").json() == history
    save(client, seed | {"id": saved["id"], "version": 1, "enabled": False})
    load(world, recording, "without")
    catch_up(world)
    assert tags() == []
    assert indexed() == []
    assert not found()

    # An interactive save can commit between building a recording's rows and checking
    # its rules. The seed is then already correct, so the worker will not write it again.
    save(client, seed | {"id": saved["id"], "version": 2})
    assert tags() == ["Seed"] and indexed() == []
    (uid,) = world.pg.execute("SELECT uid FROM radio.recording").fetchone()
    world.run(lambda conn: rule_step.apply(conn, uid))
    assert tags() == expected
    assert indexed() == [(expected,)]


def test_late_transcript_updates_automatic_tags(world: World) -> None:
    recording = data.Recording("speech", "EX-Receiver", calls.SIX, calls.CHANNEL)
    recording.add("calls", "dmr", **calls.lamp(5, "three"))
    load(world, recording)
    catch_up(world)
    client = world.browser()
    reply = client.get("/api/v1/search", params={"q": "kind:call"})
    assert reply.status_code == 200, reply.text
    [call] = reply.json()["items"]
    key = call["key"]
    for word in ("Lantern", "Whistle"):
        save(client, DRAFT | {"name": word, "tag": word, "search": {"q": f"said:{word}"}})

    def tags() -> list[tuple[str, bool]]:
        reply = client.get(f"/api/v1/edits/items/{key}", params={"recording": call["recording"]})
        assert reply.status_code == 200, reply.text
        return [(tag["name"], tag["automatic"]) for tag in reply.json()["tags"]]

    def follow() -> None:
        on(world, search_items.transcripts)
        catch_up(world)

    assert tags() == []
    calls.transcripts(world.pg, {"ex-lamp-three.mp3": key})
    follow()
    assert tags() == [("Lantern", True)], "late transcript did not apply its automatic tag"

    world.pg.execute(
        "UPDATE radio.transcript SET text=%s WHERE event_key=%s", ("bring the whistle", key)
    )
    follow()
    assert tags() == [("Whistle", True)]

    world.pg.execute("DELETE FROM radio.transcript WHERE event_key=%s", (key,))
    follow()
    assert tags() == []


def test_load_resolves_tag_dependencies(world: World) -> None:
    client = world.browser()
    weather = save(client, DRAFT | {"tag": "Weather"})["rule"]
    save(client, DRAFT | {"name": "Archive", "tag": "Filed", "search": {"q": "tag:weather"}})
    save(client, DRAFT | {"name": "All", "tag": "Both", "search": {"q": "tag:Filed tag:Weather"}})
    save(client, DRAFT | {"name": "Cycle", "tag": "Weather", "search": {"q": "tag:Filed"}})
    save(client, DRAFT | {"name": "Self", "tag": "Alone", "search": {"q": "tag:Alone"}})
    world.load("first", ("rain", 1), ("clear", 2))
    catch_up(world)
    assert world.tagged("Filed") == ["rain"]
    assert world.tagged("Both") == ["rain"]
    assert world.tagged("Weather") == ["rain", "rain"]
    assert not world.tagged("Alone")
    path = "/api/v1/changes"
    first = client.get(path).json()
    assert sorted(one["edit"]["name"] for one in first["changes"][:4]) == [
        "All",
        "Archive",
        "Cycle",
        "Weather",
    ]
    world.load("first", ("rain", 1), ("clear", 2), version="same")
    catch_up(world)
    assert client.get(path).json() == first
    save(
        client,
        DRAFT | {"id": weather["id"], "version": 1, "tag": "Weather", "search": {"q": "snow"}},
    )
    world.load("first", ("rain", 1), ("snow", 2), version="2")
    catch_up(world)
    assert world.tagged("Both") == ["snow"]
    assert world.tagged("Filed") == ["snow"]
    assert world.tagged("Weather") == ["snow", "snow"]
    post(client, "/preview", DRAFT | {"search": {"q": "-tag:Weather"}}, 400)


def test_partial_undo_with_multiple_owned_tags(world: World) -> None:
    old = world.load("old", *((f"rain {n}", n) for n in range(45)))
    catch_up(world)
    client = world.browser()
    source = save(client, DRAFT | {"tag": "First"})["rule"]["id"]
    draft = DRAFT | {"id": source}
    second = save(client, draft | {"tag": "Second", "version": 1})
    save(client, draft | {"tag": "Third", "version": 2})
    path = f"/api/v1/changes/{second['change']}/undo"
    undo = client.post(path, json={})
    assert undo.status_code == 200 and undo.json()["counts"]["held"] > 0
    assert world.tagged("First") == world.tagged("Third") == sorted(old)
    change(client, "tag", True, old["rain 0"], tag="First")
    current = draft | {"tag": "Third", "version": 3}
    parts = post(client, "/preview", current)["lists"]
    assert [parts[name]["count"] for name in ("add", "already", "remove")] == [0, 45, 45]
    fourth = draft | {"tag": "Fourth", "version": 3}
    preview = post(client, "/preview", fourth)
    for group in ("add", "remove"):
        part = preview["lists"][group]
        assert part["count"] == 45
        edge = part["items"][-1]
        rest = post(
            client,
            "/preview",
            fourth | {"token": preview["token"], "after": edge["key"] + edge["recording"]},
        )
        assert [item["key"] for item in part["items"] + rest["lists"][group]["items"]] == [
            old[f"rain {n}"] for n in reversed(range(45))
        ]
    saved = save(client, fourth)
    assert world.tagged("First") == ["rain 0"]
    assert not world.tagged("Third")
    assert world.tagged("Fourth") == sorted(old)
    where = pair(world, old["rain 0"])
    item = client.get(
        f"/api/v1/edits/items/{where['key']}", params={"recording": where["recording"]}
    )
    tags = {tag["name"]: tag for tag in item.json()["tags"]}
    assert tags["First"]["manual"] and not tags["First"]["automatic"]
    assert tags["Fourth"]["rules"] == [{"id": source, "name": "Weather", "version": 4}]
    assert save(client, fourth | {"version": 4})["change"] is None
    change_path = f"/api/v1/changes/{saved['change']}"
    assert client.get(change_path).json()["counts"]["done"] == 3 * 45 + 1
    assert client.post(change_path + "/undo", json={}).status_code == 200
    assert world.tagged("First") == sorted([*old, "rain 0"])
    assert world.tagged("Third") == sorted(old)
    assert not world.tagged("Fourth")


def test_search_preview_checks_more_than_the_count(world: World) -> None:
    old = world.load("old", ("rain cloud", 1), ("sun", 2))
    catch_up(world)
    client = world.browser()
    result = client.get(
        "/api/v1/search", params={"q": "rain", "filter": '{"kinds":["message"]}'}
    ).json()
    preview = post(client, "/preview", DRAFT)
    assert preview["rule"]["filter"] == result["filter"]
    assert (
        [one["key"] for one in preview["lists"]["add"]["items"]]
        == [one["key"] for one in result["items"]]
        == [old["rain cloud"]]
    )
    draft = DRAFT | {"id": preview["rule"]["id"], "token": preview["token"]}
    post(client, "/save", DRAFT, 409)
    post(client, "/save", draft | {"search": {"q": "cloud"}}, 409)
    world.load("old", ("rain shower", 3), ("sun", 2), version="2")
    catch_up(world)
    post(client, "/save", draft, 409)
    assert client.get(ROOT).json()["rules"] == []
    assert not world.tagged("Review")
    change(client, "rule", {}, status=400)
    change(client, "veto", True, old["sun"], status=400)


def test_the_preview_covers_every_page_and_undo_restores_both_slots(world: World) -> None:
    old = world.load("rain", *((f"rain {n}", n) for n in range(55)))
    catch_up(world)
    client = world.browser()
    preview = post(client, "/preview", DRAFT)
    part = preview["lists"]["add"]
    assert part["count"] == 55 and part["more"]
    edge = part["items"][-1]
    draft = DRAFT | {"id": preview["rule"]["id"], "token": preview["token"]}
    assert part["after"] == edge["key"] + edge["recording"]
    page = draft | {"after": part["after"]}
    rest = post(client, "/preview", page)["lists"]["add"]
    assert not rest["more"] and rest["after"] is None
    assert [item["key"] for item in part["items"] + rest["items"]] == [
        old[f"rain {n}"] for n in reversed(range(55))
    ]
    change(client, "tag", True, old["rain 0"], tag="Review")
    post(client, "/preview", page, 409)
    post(client, "/save", draft, 409)
    assert world.tagged("Review") == ["rain 0"]
    created = save(client, DRAFT)
    assert world.tagged("Review") == sorted([*old, "rain 0"])
    path = f"/api/v1/changes/{created['change']}"
    assert client.post(path + "/undo", json={}).status_code == 200
    assert client.get(ROOT).json()["rules"] == []
    assert world.tagged("Review") == ["rain 0"]
    assert client.post(path + "/redo", json={}).status_code == 200
    assert client.get(ROOT).json()["rules"] == [created["rule"]]
    assert world.tagged("Review") == sorted([*old, "rain 0"])


def test_sources_veto_new_load_and_history(world: World) -> None:
    old = world.load("old", ("rain cloud", 1), ("sun", 2))
    catch_up(world)
    client = world.browser()
    key = old["rain cloud"]
    item = pair(world, key)
    change(client, "tag", True, key, tag="Review")
    first = save(client, DRAFT)
    assert first["lists"]["already"]["items"][0]["key"] == key
    second = save(client, DRAFT | {"name": "Another"})
    one, two = first["rule"]["id"], second["rule"]["id"]
    path = f"/api/v1/edits/items/{key}"

    def tag():
        return client.get(path, params={"recording": item["recording"]}).json()["tags"][0]

    assert tag()["manual"]
    assert {rule["id"]: rule["name"] for rule in tag()["rules"]} == {one: "Weather", two: "Another"}
    assert world.tagged("Review") == ["rain cloud"] * 3
    exclusion = {"item": item, "tag": tag()["id"], "version": 1}
    veto = post(client, f"/{one}/exclude", exclusion)
    assert tag()["rules"] == [{"id": two, "name": "Another", "version": 1}]
    assert client.post(f"/api/v1/changes/{veto['change']}/undo", json={}).status_code == 200
    assert world.tagged("Review") == ["rain cloud"] * 3
    post(client, f"/{one}/exclude", exclusion)
    rerun = DRAFT | {"id": one, "version": 1}
    result = save(client, rerun)
    assert result["change"] is None
    assert result["lists"]["excluded"]["count"] == 1
    off = DRAFT | {"id": two, "name": "Another", "version": 1, "enabled": False}
    disabled = save(client, off)
    assert disabled["lists"]["remove"]["items"][0]["key"] == key
    assert tag()["manual"] and not tag()["automatic"]
    assert world.tagged("Review") == ["rain cloud"]
    post(client, "/preview", off, 409)
    revised = save(client, rerun | {"name": "Revised"})
    assert revised["rule"]["version"] == 2
    assert not tag()["automatic"]
    history = "/api/v1/changes"
    before = client.get(history).json()["changes"]
    world.load("new", ("rain again", 1), ("rain later", 2), ("clear", 3))
    catch_up(world)
    assert world.tagged("Review") == ["rain again", "rain cloud", "rain later"]
    changes = client.get(history).json()["changes"]
    assert changes[1:] == before
    assert changes[0]["edit"] == {"kind": "rule", "name": "Revised", "version": 2}
    catch_up(world)
    assert client.get(history).json()["changes"] == changes
    undo = client.post(f"{history}/{changes[0]['id']}/undo", json={})
    assert undo.status_code == 200 and undo.json()["counts"]["undone"] == 2
    catch_up(world)
    assert world.tagged("Review") == ["rain cloud"]
