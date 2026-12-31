"""Invented imports through the alert preview, worker and shared inbox."""

import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Thread
from time import monotonic, sleep

import pytest
from psycopg import AsyncCursor
from psycopg.errors import CheckViolation
from starlette.testclient import TestClient

from airsweeper.config import load as config
from airsweeper.harvest import replica
from airsweeper.viewer import alert_delivery, jobs, worker
from airsweeper.viewer.db import Database
from airsweeper.viewer.refresh import alerts, search_items
from airsweeper.viewer.settings import resolve
from tests.viewer.data import Recording, calls
from tests.viewer.test_calls import group, keys
from tests.viewer.test_edits import World, change, world
from tests.viewer.test_follows import GROUP, follow
from tests.viewer.test_follows import PATH as FOLLOWS
from tests.viewer.test_receptions import _choose, _read
from tests.viewer.test_refresh import catch_up, load, on
from tests.viewer.test_rules import DRAFT, save
from tests.viewer.test_unknown import family

pytest_plugins = ["tests.test_listen_search"]
__all__ = ["world"]

ROOT = "/api/v1/alerts"


def post(client: TestClient, path: str, draft: dict, status: int = 200) -> dict:
    reply = client.post(ROOT + path, json=draft)
    assert reply.status_code == status, reply.text
    return reply.json()


def preview(client: TestClient, draft: dict, count: int) -> dict:
    found = post(client, "/preview", draft)
    assert found["count"] == count
    return draft | {"token": found["token"]}


def inbox(client: TestClient) -> dict:
    result = client.get(ROOT)
    assert result.status_code == 200, result.text
    return {one["name"]: one for one in result.json()["alerts"]}


def test_target_only_digest_survives_restart(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    url = "http://127.0.0.1/topic"
    with world.config.open("a") as file:
        file.write(f"[[viewer.alert_targets]]\nurl='{url}'\n")
    world.settings = resolve(config(world.config).viewer, world.folder)
    monkeypatch.setattr(jobs, "settings", world.settings)
    client = world.browser()
    enable(client, name="Pages", when="word", word="lantern")
    world.load("batch", ("red lantern", 1), ("blue lantern", 2))
    catch_up(world)

    def interrupted(destination: str, count: int, path: str) -> None:
        raise RuntimeError("worker stopped before sending")

    monkeypatch.setattr(alerts.webhook, "send", interrupted)
    with pytest.raises(RuntimeError, match="worker stopped"):
        on(world, alerts.notify)
    assert client.get(ROOT).json()["delivery"] == {"targets": 1, "queued": 1, "retrying": 0}
    assert world.pg.execute("SELECT pending FROM viewer.follow").fetchall() == [(0,)]
    sent = []
    monkeypatch.setattr(alerts.webhook, "send", lambda url, count, path: sent.append((url, count)))
    world.pg.execute("UPDATE viewer.alert_delivery SET due=now()")
    on(world, alerts.deliver)
    catch_up(world)
    on(world, alerts.notify)
    on(world, alerts.deliver)
    assert sent == [(url, 2)]
    assert client.get(ROOT).json()["delivery"]["queued"] == 0
    assert inbox(client)["Pages"]["unread"]["count"] == 2


def test_preview_rechecks_and_only_future_matches_reach_the_inbox(world: World) -> None:
    world.load("old", ("a red lantern", 1), ("a light", 2))
    catch_up(world)
    client = world.browser()
    draft = {"name": "Light", "when": "word", "word": "lantern"}
    saved = preview(client, draft, 1)
    post(client, "/save", saved | {"word": "light"}, 409)
    world.load("extra", ("another lantern", 3))
    catch_up(world)
    post(client, "/save", saved, 409)
    assert not inbox(client)
    saved = post(client, "/save", preview(client, draft, 2))
    assert inbox(client)["Light"]["unread"] is None
    keys = world.load("later", ("LANTERN!", 4), ("lanterns", 5))
    catch_up(world)
    first = inbox(client)["Light"]["unread"]
    assert first["count"] == 1 and first["items"][0]["key"] == keys["LANTERN!"]
    world.load("later", ("LANTERN!", 4), ("lanterns", 5), version="2")
    catch_up(world)
    assert inbox(client)["Light"]["unread"] == first
    world.load("another", ("lantern", 6))
    catch_up(world)
    other = world.browser()
    path = "/" + saved["id"]
    post(other, path + "/seen", {"marker": first["marker"]}, 409)
    now = inbox(other)["Light"]["unread"]
    assert now["count"] == 2
    post(other, path + "/seen", {"marker": now["marker"]})
    state = inbox(client)["Light"]
    assert state["unread"] is None and state["seen"]["count"] == 2
    post(client, path + "/off", {})
    world.load("quiet", ("lantern", 7))
    catch_up(world)
    state = inbox(client)["Light"]
    assert not state["enabled"] and state["unread"] is None
    post(client, "/save", preview(client, {"follow": saved["id"]}, 5))
    world.load("quiet", ("lantern", 7), version="2")
    catch_up(world)
    state = inbox(client)["Light"]
    assert state["enabled"] and state["unread"] is None


def enable(client: TestClient, count: int = 0, **rule) -> str:
    return post(client, "/save", preview(client, rule, count))["id"]


def test_edit_and_snooze_keep_history_without_replaying_matches(world: World) -> None:
    client = world.browser()
    key = enable(client, name="Light", when="word", word="lantern")
    world.load("first", ("lantern", 1), ("moon", 2))
    catch_up(world)
    old = inbox(client)["Light"]
    assert old["unread"]["count"] == 1
    assert "revision" in old, "No alert revision for checked edits"
    draft = {
        "edit": key,
        "revision": old["revision"],
        "name": "Night",
        "when": "word",
        "word": "moon",
    }
    approved = preview(client, draft, 1)
    assert post(client, "/save", approved)["id"] == key
    post(client, "/save", approved, 409)
    current = inbox(client)["Night"]
    assert current["unread"] == old["unread"]
    path = f"/{key}/snooze"
    post(client, path, {"minutes": -1, "revision": current["revision"]}, 400)
    post(client, path, {"minutes": 60, "revision": current["revision"]})
    world.load("quiet", ("moon", 3))
    catch_up(world)
    paused = inbox(world.browser())["Night"]
    assert paused["snoozed_until"] and paused["unread"] == old["unread"]
    assert world.pg.execute("SELECT count(*) FROM viewer.alert_delivery").fetchone() == (0,)
    world.pg.execute(
        "UPDATE viewer.follow SET alert=alert || jsonb_build_object('snoozed_until',now()-interval '1 minute')"
    )
    world.load("quiet", ("moon", 3), version="2")
    world.load("next", ("lantern", 4), ("new moon", 5))
    catch_up(world)
    resumed = inbox(client)["Night"]
    assert not resumed.get("snoozed_until")
    assert resumed["unread"]["count"] == 2
    assert resumed["unread"]["items"][1:] == old["unread"]["items"]


def _alert_with_pending(world: World, client: TestClient, monkeypatch: pytest.MonkeyPatch) -> str:
    monkeypatch.setattr(
        jobs, "settings", replace(world.settings, alert_webhook="http://127.0.0.1/digest")
    )
    key = follow(client, {"kinds": ["message"]}).rsplit("/", 1)[1]
    enable(client, follow=key)
    world.load("first", ("paper lantern", 1))
    catch_up(world)
    first = inbox(client)["Lamp"]
    post(client, f"/{key}/seen", {"marker": first["unread"]["marker"]})
    post(client, f"/{key}/snooze", {"minutes": 60, "revision": first["revision"]})
    # Let the snooze expire without sleeping. A later match can now be pending.
    world.pg.execute(
        "UPDATE viewer.follow SET alert=alert || jsonb_build_object('snoozed_until',now()-interval '1 minute')"
        " WHERE id=%s",
        (key,),
    )
    world.load("second", ("blue lantern", 2))
    catch_up(world)
    return key


def _pending(world: World, key: str) -> tuple[int, list[tuple[str, bool]]]:
    [(count,)] = world.pg.execute(
        "SELECT pending FROM viewer.follow WHERE id=%s", (key,)
    ).fetchall()
    calls = world.pg.execute(
        "SELECT key,waiting FROM viewer.alert_call WHERE follow=%s ORDER BY key", (key,)
    ).fetchall()
    return count, calls


@pytest.mark.parametrize("checked", [True, False], ids=["checked", "legacy"])
def test_alert_off_preserves_history(
    world: World, monkeypatch: pytest.MonkeyPatch, checked: bool
) -> None:
    client = world.browser()
    key = _alert_with_pending(world, client, monkeypatch)
    before = inbox(client)["Lamp"]
    assert before["listed"] and before["enabled"]
    assert before["seen"]["count"] == before["unread"]["count"] == 1
    item = before["unread"]["items"][0]["key"]
    assert _pending(world, key) == (1, [(item, True)])
    receipts = "SELECT ref FROM viewer.alert_key WHERE follow=%s ORDER BY ref"
    history = world.pg.execute(receipts, (key,)).fetchall()
    assert history
    path = f"/{key}/off-if-current" if checked else f"/{key}/off"
    draft = {"revision": before["revision"]} if checked else {}
    if checked:
        for headers, status, code in (
            ({"Origin": "http://elsewhere.invalid"}, 403, "foreign_origin"),
            ({"Content-Type": "text/plain"}, 415, "not_json"),
        ):
            forbidden = client.post(ROOT + path, headers=headers, json=draft)
            assert forbidden.status_code == status and forbidden.json()["error"]["code"] == code
        token = world.folder / "reader.key"
        token.touch(mode=0o600)
        token.write_text("r" * 40)
        with world.config.open("a") as config_file:
            config_file.write("[viewer.auth]\nmode='token'\nreader_token_file='reader.key'\n")
        world.settings = resolve(config(world.config).viewer, world.folder, auth_supported=True)
        reader = world.browser()
        reader.headers["Authorization"] = "Bearer " + "r" * 40
        assert inbox(reader)["Lamp"] == before
        assert post(reader, path, draft, 403)["error"]["code"] == "owner_required"
        assert inbox(client)["Lamp"] == before and _pending(world, key) == (1, [(item, True)])
    assert post(client, path, draft) == {}
    after = inbox(client)["Lamp"]
    assert after["revision"] != before["revision"]
    assert after == before | {"enabled": False, "revision": after["revision"]}
    assert client.get(FOLLOWS).json()["follows"] == [{"id": key, "name": "Lamp"}]
    assert _pending(world, key) == (0, [(item, False)])
    assert world.pg.execute(receipts, (key,)).fetchall() == history
    assert world.pg.execute(
        "SELECT alert ? 'snoozed_until' FROM viewer.follow WHERE id=%s", (key,)
    ).fetchone() == (False,)
    if checked:
        assert post(client, path, draft, 409)["error"]["code"] == "stale_preview"
        assert post(client, path, {"revision": after["revision"]}) == {}
        assert inbox(client)["Lamp"] == after


def test_alert_off_if_current_rejects_changed_or_missing(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = world.browser()
    key = _alert_with_pending(world, client, monkeypatch)
    before = inbox(client)["Lamp"]
    pending = _pending(world, key)
    assert pending == (1, [(before["unread"]["items"][0]["key"], True)])
    path = f"/{key}/off-if-current"
    assert post(client, path, {}, 409)["error"]["code"] == "stale_preview"
    assert inbox(client)["Lamp"] == before and _pending(world, key) == pending

    # A competing edit holds the row while the request still has the old revision.
    with ThreadPoolExecutor(1) as pool:
        with world.pg.transaction():
            world.pg.execute(
                """UPDATE viewer.follow SET alert=alert || '{"when":"word","word":"beacon"}'
                WHERE id=%s""",
                (key,),
            )
            result = pool.submit(post, client, path, {"revision": before["revision"]}, 409)
            end = monotonic() + 4
            while not world.pg.execute(
                "SELECT 1 FROM pg_locks WHERE NOT granted AND %s=ANY(pg_blocking_pids(pid))",
                (world.pg.info.backend_pid,),
            ).fetchone():
                assert not result.done() and monotonic() < end, (
                    "the write did not wait for the edit"
                )
                sleep(0.02)
        assert result.result(timeout=15)["error"]["code"] == "stale_preview"

    after = inbox(client)["Lamp"]
    assert after["revision"] != before["revision"]
    assert after == before | {"revision": after["revision"], "when": "word", "word": "beacon"}
    assert _pending(world, key) == pending


def test_plain_words_find_public_edits_on_encrypted_calls(world: World) -> None:
    client = world.browser()
    public: dict = {"name": "Public", "search": {"q": "orchard spindle plum"}}
    private: dict = {"name": "Private", "search": {"q": "orchard apricot"}}
    speech: dict = {"name": "Speech", "when": "word", "word": "orchard"}
    for rule in (public, private, speech):
        enable(client, **rule)
    load(world, calls.recordings()[0])
    key = keys(world)["encrypted-skip"]
    change(client, "tag", True, key, tag="Orchard")
    change(client, "note", "Check spindle", key)
    change(client, "correction", {"opcode": "plum", "reading": "apricot"}, key, subject="system")
    catch_up(world)
    result = client.get("/api/v1/search", params={"q": "orchard spindle plum"})
    assert [row["key"] for row in result.json()["items"]] == [key]
    preview(client, private, 0)
    preview(client, speech, 0)
    preview(client, public, 1)
    found = inbox(client)
    assert found["Private"]["unread"] is None and found["Speech"]["unread"] is None
    assert [item["key"] for item in found["Public"]["unread"]["items"]] == [key]


def _pair(kind: str) -> list[Recording]:
    pair = [Recording(f"pair-{n}", f"EX-Radio-{n}", calls.SIX, calls.CHANNEL) for n in (1, 2)]
    for made in pair:
        if kind == "call":
            made.add("calls", "dmr", **calls.lamp(10, made.name, source="EX-302"))
        else:
            made.heard("dmr", 10, decoded={"text": "example pair", "source": "EX-302"})
    return pair


@pytest.mark.parametrize(
    ("kind", "delivery"),
    [("call", "waiting"), ("call", "sent"), ("call", "same batch"), ("message", "waiting")],
)
def test_later_matching_copy_can_be_separated(
    world: World, monkeypatch: pytest.MonkeyPatch, kind: str, delivery: str
) -> None:
    sent = []
    monkeypatch.setattr(
        jobs, "settings", replace(world.settings, alert_webhook="http://127.0.0.1/digest")
    )
    monkeypatch.setattr(alerts.webhook, "send", lambda url, count, path: sent.append(count))
    client = world.browser()
    rule: dict = {"name": "Pair", "search": {"q": f"kind:{kind}"}}
    enable(client, **rule)
    first, second = _pair(kind)
    load(world, first)
    if delivery != "same batch":
        catch_up(world)
        if delivery == "sent":
            on(world, alerts.notify)
    load(world, second)
    group(world)
    catch_up(world)
    one = inbox(client)["Pair"]["unread"]
    assert one["count"] == 1
    copies = _read(client, one["items"][0])["items"]
    assert len(copies) == 2
    _choose(client, copies, "separate")
    preview(client, rule, 2)
    on(world, alerts.notify)
    split = inbox(client)["Pair"]["unread"]
    assert split["count"] == 2
    assert {(i["key"], i["recording"]) for i in split["items"]} == {
        (i["key"], i["recording"]) for i in copies
    }
    assert sent == ([1] if delivery == "sent" else [2])
    later = next(i for i in copies if i["recording"] == second.source["uid"][:32])
    _choose(client, copies, {"key": later["key"], "recording": later["recording"]})
    on(world, alerts.notify)
    joined = inbox(client)["Pair"]["unread"]
    assert joined["count"] == 1 and joined["items"][0]["recording"] == later["recording"]
    assert sent == ([1] if delivery == "sent" else [2])


def test_rechecking_a_seen_reception_cannot_attach_it_to_a_new_alert(world: World) -> None:
    client = world.browser()
    key = enable(client, name="Pair", search={"q": "kind:call"})
    first, second = _pair("call")
    load(world, first)
    catch_up(world)
    original = inbox(client)["Pair"]["unread"]
    post(client, f"/{key}/seen", {"marker": original["marker"]})
    load(world, second)
    group(world)
    copies = _read(client, original["items"][0])["items"]
    _choose(client, copies, "separate")
    catch_up(world)
    new = inbox(client)["Pair"]["unread"]
    assert new["count"] == 1 and new["items"][0]["recording"] == second.source["uid"][:32]
    _choose(client, copies, "reset")
    world.pg.execute("DELETE FROM viewer_derived.loaded")
    catch_up(world)
    _choose(client, copies, "separate")
    on(world, alerts.notify)
    assert inbox(client)["Pair"]["unread"] == new


def test_unread_calls_follow_late_grouping_without_repeating_alerts(world: World) -> None:
    client = world.browser()
    rule: dict = {"name": "Voice", "search": {"q": "kind:call"}, "when": "match"}
    key = enable(client, **rule)
    load(world, calls.tuned())
    catch_up(world)
    first = inbox(client)["Voice"]["unread"]
    assert first["count"] == 6
    replica.refresh(world.pg, "example")
    world.pg.execute("GRANT SELECT ON ALL TABLES IN SCHEMA radio TO example_read,example_edit")
    catch_up(world)
    on(world, alerts.notify)
    preview(client, rule, 2)
    new = inbox(client)["Voice"]["unread"]
    assert new["count"] == 2
    assert {item["key"] for item in new["items"]} == {
        keys(world)[f"ex-tuned-{turn}-400.mp3"] for turn in ("first", "second")
    }
    post(client, f"/{key}/seen", {"marker": first["marker"]}, 409)
    replica.refresh(world.pg, "example")
    on(world, alerts.notify)
    assert inbox(client)["Voice"]["unread"] == new
    world.pg.execute("DELETE FROM radio.conversations")
    on(world, alerts.notify)
    split = inbox(client)["Voice"]["unread"]
    assert split["count"] == 6 and len(split["items"]) == 5
    post(client, f"/{key}/seen", {"marker": split["marker"]})
    replica.refresh(world.pg, "example")
    on(world, alerts.notify)
    assert inbox(client)["Voice"]["unread"] is None
    assert inbox(client)["Voice"]["seen"] == split


def test_regroup_corrects_unsent_digest_only(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    sent = []
    monkeypatch.setattr(
        jobs, "settings", replace(world.settings, alert_webhook="http://127.0.0.1/digest")
    )
    monkeypatch.setattr(alerts.webhook, "send", lambda url, count, path: sent.append(count))
    client = world.browser()
    enable(client, name="All", search={"q": "kind:call,message"})
    load(world, calls.tuned())
    world.load("plain", ("one message", 1))
    catch_up(world)
    assert inbox(client)["All"]["unread"]["count"] == 7
    group(world)
    on(world, alerts.notify)
    combined = inbox(client)["All"]["unread"]
    assert combined["count"] == 3 and sent == [3]
    assert sorted(item["kind"] for item in combined["items"]) == ["call", "call", "message"]
    world.pg.execute("DELETE FROM radio.conversations")
    on(world, alerts.notify)
    assert inbox(client)["All"]["unread"]["count"] == 7
    assert sent == [3]


def test_follow_copies_and_late_speech(world: World) -> None:
    first, second, _ = calls.recordings()
    client = world.browser()
    path = follow(client, GROUP)
    enable(client, follow=path.split("/")[-1])
    enable(client, name="Words", when="word", word="lantern")
    enable(client, name="Private", search={"q": "encrypted:yes"})
    load(world, first)
    catch_up(world)
    before = inbox(client)
    assert before["Lamp"]["unread"]["count"] == 4
    assert before["Private"]["unread"]["items"][0]["key"] == keys(world)["encrypted-skip"]
    assert before["Words"]["unread"] is None
    load(world, second)
    group(world)
    catch_up(world)
    assert inbox(client)["Lamp"]["unread"] == before["Lamp"]["unread"]
    calls.transcripts(world.pg, keys(world))
    on(world, search_items.transcripts)
    catch_up(world)
    unread = inbox(client)["Words"]["unread"]
    assert unread["count"] == 1
    assert unread["items"][0]["key"] == keys(world)["ex-lamp-three.mp3"]
    assert calls.WORDS not in str(unread)
    # A later decoder can mark the body protected before its old index row changes.
    world.pg.execute(
        """UPDATE radio.event SET fields='{"decoded":{"protected":true}}'
        WHERE event_key=%s""",
        (keys(world)["ex-lamp-three.mp3"],),
    )
    preview(client, {"name": "Body", "when": "word", "word": "lantern"}, 0)
    preview(client, {"name": "Text", "search": {"q": "said:lantern"}}, 0)
    change(client, "note", "orchard", keys(world)["ex-lamp-three.mp3"])
    enable(client, name="Mixed", search={"q": "orchard lantern"})
    enable(client, name="Protected", when="word", word="lantern")
    preview(client, {"name": "Note", "search": {"q": "orchard"}}, 1)
    # Recheck the load while the index still holds the old transcript.
    world.pg.execute("UPDATE viewer_derived.loaded SET stamp=NULL WHERE step='watch_follows'")
    catch_up(world)
    after = inbox(client)
    assert after["Mixed"]["unread"] is None and after["Protected"]["unread"] is None
    preview(client, {"name": "Public", "search": {"q": "EX-303"}}, 1)
    post(
        client, "/" + path.split("/")[-1] + "/seen", {"marker": before["Lamp"]["unread"]["marker"]}
    )
    assert client.get(path).json()["calls"] == 4
    assert client.delete(ROOT + "/" + path.split("/")[-1]).status_code == 200
    assert "Lamp" not in inbox(client) and client.get(path).status_code == 200


def test_removing_follow_keeps_alert_history(world: World) -> None:
    client = world.browser()
    path = follow(client, GROUP)
    key = path.rsplit("/", 1)[1]
    assert enable(client, follow=key) == key
    load(world, calls.recordings()[0])
    catch_up(world)
    first = inbox(client)["Lamp"]["unread"]
    post(client, f"/{key}/seen", {"marker": first["marker"]})
    later = Recording("later", "EX-Receiver-1", calls.SIX + timedelta(hours=1), calls.CHANNEL)
    later.add("calls", "dmr", **calls.lamp(10, "later", source="EX-301"))
    load(world, later)
    catch_up(world)
    before = inbox(client)["Lamp"]
    assert before["id"] == key and before["listed"] and before["enabled"]
    assert before["seen"] == first and before["unread"]["count"] == 1

    report = client.get(path)
    assert report.status_code == 200, report.text
    mark = client.post(path + "/seen", json={"marker": report.json()["marker"]})
    assert mark.status_code == 200, mark.text
    seen = "SELECT 1 FROM viewer.follow_seen WHERE follow=%s"
    assert world.pg.execute(seen, (key,)).fetchone() is not None

    def alert_rows() -> tuple[list[tuple], list[tuple]]:
        receipts = world.pg.execute(
            "SELECT ref FROM viewer.alert_key WHERE follow=%s ORDER BY ref", (key,)
        ).fetchall()
        unread = world.pg.execute(
            "SELECT * FROM viewer.alert_call WHERE follow=%s ORDER BY recording,key", (key,)
        ).fetchall()
        return receipts, unread

    history = alert_rows()
    assert all(history)
    removed = client.delete(path)
    assert removed.status_code == 200, removed.text
    assert client.get(FOLLOWS).json()["follows"] == []
    assert client.get(path).status_code == 404
    after = inbox(client)
    assert "Lamp" in after, "Stopping a follow deleted its alert"
    assert after["Lamp"] == before | {"listed": False}
    assert alert_rows() == history
    assert world.pg.execute(seen, (key,)).fetchone() is None
    assert world.pg.execute("SELECT marked FROM viewer.follow WHERE id=%s", (key,)).fetchone() == (
        None,
    )


def test_removing_follow_without_alert_deletes_it(world: World) -> None:
    client = world.browser()
    path = follow(client, GROUP)
    key = path.rsplit("/", 1)[1]
    assert client.get(FOLLOWS).json()["follows"] == [{"id": key, "name": "Lamp"}]
    removed = client.delete(path)
    assert removed.status_code == 200, removed.text
    assert client.get(FOLLOWS).json()["follows"] == []
    # An unlisted follow can still be used to set up an alert. A deleted one cannot.
    post(client, "/preview", {"follow": key}, 404)


def test_removing_both_roles_leaves_no_follow(world: World) -> None:
    following, alerting = world.browser(), world.browser()
    path = follow(following, GROUP)
    key = path.rsplit("/", 1)[1]
    assert enable(alerting, follow=key) == key

    def waiting_for(blocker: int) -> int:
        end = monotonic() + 4
        while True:
            if row := world.pg.execute(
                "SELECT pid FROM pg_locks WHERE NOT granted AND %s=ANY(pg_blocking_pids(pid))",
                (blocker,),
            ).fetchone():
                return row[0]
            assert monotonic() < end, "the delete did not join the row lock queue"
            sleep(0.02)

    # Queue both requests while the row is still listed. Following must win the lock first.
    with ThreadPoolExecutor(2) as pool:
        with world.pg.transaction():
            world.pg.execute("SELECT id FROM viewer.follow WHERE id=%s FOR UPDATE", (key,))
            removed_follow = pool.submit(following.delete, path)
            first = waiting_for(world.pg.info.backend_pid)
            removed_alert = pool.submit(alerting.delete, f"{ROOT}/{key}")
            waiting_for(first)
        for removal in (removed_follow, removed_alert):
            reply = removal.result(timeout=15)
            assert reply.status_code == 200, reply.text
    row = world.pg.execute("SELECT 1 FROM viewer.follow WHERE id=%s", (key,)).fetchone()
    assert row is None, "Concurrent follow and alert removal left an orphan"


def _alert_plans(monkeypatch):
    execute = AsyncCursor.execute
    work = []

    async def explain(cursor, query, *args, **kwargs):
        if isinstance(query, bytes) and b"bit_xor" in query:
            async with (
                cursor.connection.transaction(force_rollback=True),
                cursor.connection.cursor() as probe,
            ):
                await execute(
                    probe,
                    b"EXPLAIN (ANALYZE, TIMING OFF, FORMAT JSON) " + query,
                    *args,
                    **kwargs,
                )
                [[plan]] = await probe.fetchall()
            nodes = [plan[0]["Plan"]]
            for node in nodes:
                nodes.extend(node.get("Plans", []))
            work.append(nodes)
        return await execute(cursor, query, *args, **kwargs)

    monkeypatch.setattr(AsyncCursor, "execute", explain)
    return work


def _call_pairs(world: World, count: int) -> None:
    for n in (1, 2):
        made = Recording(f"pair-{n}", f"EX-Radio-{n}", calls.SIX, calls.CHANNEL)
        for i in range(count):
            made.add("calls", "dmr", **calls.lamp(10 + 4 * i, f"{n}-{i}", source="EX-302"))
        load(world, made)
    catch_up(world)
    group(world)


def test_alert_work_with_underestimated_calls(world: World, monkeypatch) -> None:
    _call_pairs(world, 300)
    world.pg.execute("UPDATE radio.conversation_members SET copy_of=NULL")
    world.pg.execute("ANALYZE radio.hot_event,radio.call,radio.conversation_members")
    plans = _alert_plans(monkeypatch)
    client = world.browser()
    enable(client, 300, name="Lamp", search={"filter": {"kinds": ["call"]}})
    assert len(plans) == 2
    later = Recording("later", "EX-Other", calls.SIX + timedelta(days=2), calls.CHANNEL)
    later.add("calls", "dmr", **calls.lamp(10, "new", source="EX-999"))
    load(world, later)
    catch_up(world)
    assert inbox(client)["Lamp"]["unread"]["items"][0]["key"] == keys(world)["ex-lamp-new.mp3"]
    # Count rejected pairs, not elapsed time. A search can look like only
    # a handful of rows to the planner even when every call matches.
    work = [
        sum(n["Actual Loops"] * n.get("Rows Removed by Join Filter", 0) for n in nodes)
        for nodes in plans
    ]
    # One pass over membership is fine. Comparing every pair is not.
    assert len(work) == 3 and work[-1] <= 600
    assert max(work) < 600 * 50, "alert joins compared calls pairwise"


def test_alert_archive_work_with_choices(world: World, monkeypatch) -> None:
    _call_pairs(world, 160)
    # Half the links come from conversations, half from reception evidence.
    world.pg.execute("""UPDATE radio.conversation_members SET copy_of=NULL
        WHERE ordinal>=160""")
    # The first choice predates a move. Its missing reference should still
    # separate the pair, just like the other 79 decisions to keep both.
    world.pg.execute("""WITH first AS (SELECT e.*,r.uid AS rec FROM radio.event e
        JOIN radio.recording r ON r.id=e.recording_id ORDER BY e.t,e.id LIMIT 1),
        anchor AS (INSERT INTO viewer.item(key,recording,kind,freq_hz,t,alone,event)
            SELECT event_key,rec,'call',freq_hz,t,true,id FROM first RETURNING id,recording),
        action AS (INSERT INTO viewer.change_set(source,edit) VALUES ('example','{}') RETURNING seq)
        INSERT INTO viewer.change(change_set,kind,subject,source,item,before,result)
        SELECT seq,'link','example','example',id,jsonb_build_object('key',repeat('a',64),
            'recording',recording),'done' FROM anchor,action""")
    world.pg.execute("""WITH refs AS (SELECT t,CASE WHEN row_number() OVER (ORDER BY e.t,e.id)=1
            THEN repeat('a',64) ELSE event_key END || r.uid::text AS ref
            FROM radio.event e JOIN radio.recording r ON r.id=e.recording_id),
        pairs AS (SELECT array_agg(ref ORDER BY ref) AS members,row_number() OVER (ORDER BY t) AS n
            FROM refs GROUP BY t)
        INSERT INTO viewer.reception_choice SELECT members,CASE WHEN n%2=0 THEN members[1] END FROM pairs""")
    world.pg.execute("ANALYZE radio.hot_event,radio.call,radio.conversation_members")
    plans = _alert_plans(monkeypatch)
    enable(world.browser(), 240, name="Pairs", search={"filter": {"kinds": ["call"]}})
    assert len(plans) == 2
    for nodes in plans:
        rejected = sum(
            n["Actual Loops"]
            * (n.get("Rows Removed by Filter", 0) + n.get("Rows Removed by Join Filter", 0))
            for n in nodes
        )
        assert rejected < 320 * 40, "alert compared unrelated saved choices"
        # A hash join can reject no rows but still rebuild its entire input
        # inside each reception lookup. Count rows read too, not only rejects.
        scanned = sum(
            n["Actual Loops"] * n["Actual Rows"] for n in nodes if n["Node Type"].endswith("Scan")
        )
        assert scanned < 320 * 100, "alert rebuilt call tables per reception"


def test_alert_copy_unit_work(world: World, monkeypatch) -> None:
    # One conversation, two independent originals and an ordinary call.
    load(world, calls.long(161))
    catch_up(world)
    group(world)
    world.pg.execute("""UPDATE radio.conversation_members m SET copy_of=o.call
        FROM radio.conversation_members o WHERE o.ordinal IN (0,8)
        AND m.ordinal>o.ordinal AND m.ordinal<CASE WHEN o.ordinal=0 THEN 8 ELSE 160 END""")
    world.pg.execute("""WITH members AS (SELECT m.ordinal,e.event_key||r.uid::text AS ref
        FROM radio.conversation_members m JOIN radio.event e ON e.id=m.call
        JOIN radio.recording r ON r.id=e.recording_id WHERE m.ordinal<8 OR m.ordinal IN (8,158))
        INSERT INTO viewer.reception_choice SELECT array_agg(ref ORDER BY ref),
            max(ref) FILTER(WHERE ordinal=158) FROM members GROUP BY ordinal<8""")
    world.pg.execute("ANALYZE radio.hot_event,radio.call,radio.conversation_members")
    plans = _alert_plans(monkeypatch)
    client = world.browser()
    draft = {"name": "Units", "search": {"filter": {"kinds": ["call"]}}}
    found = post(client, "/preview", draft)
    assert found["count"] == 10
    stored = keys(world)
    assert [item["key"] for item in found["items"]] == [
        stored[f"ex-long-{n}.mp3"] for n in (160, 158, 7, 6, 5)
    ]
    key = post(client, "/save", draft | {"token": found["token"]})["id"]
    assert world.pg.execute(
        "SELECT count(*) FROM viewer.alert_key WHERE follow=%s", (key,)
    ).fetchone() == (161,)
    assert len(plans) == 2
    for nodes in plans:
        reads = sum(
            n["Actual Loops"] * n["Actual Rows"]
            for n in nodes
            if n.get("Relation Name") == "hot_event"
        )
        assert reads < 161 * 10, "archive expanded every known copy against every peer"


def test_rare_daily_work(world: World, monkeypatch) -> None:
    made = Recording("busy", "EX-Radio", calls.SIX, calls.CHANNEL)
    made.heard("dmr", 1, decoded={"type": "control"})
    load(world, made)
    catch_up(world)
    [(first,)] = world.pg.execute("SELECT event_key FROM radio.frame")
    world.pg.execute("""INSERT INTO radio.event(t,freq_hz,uid,event_key_bytes,recording_id,
            protocol_id,decoder_id,kind,checked)
        SELECT t+n*interval '1 ms',freq_hz,left(encode(k,'hex'),32)::uuid,k,recording_id,
            protocol_id,decoder_id,kind,checked FROM radio.frame
        CROSS JOIN (SELECT n,sha256(int8send(n)) k FROM generate_series(1,4096) n) keys""")
    world.pg.execute("ANALYZE radio.frame")
    plans = _alert_plans(monkeypatch)
    client = world.browser()
    draft = {"name": "Busy", "when": "rare", "search": {"q": "kind:frame"}}
    result = post(client, "/preview", draft)
    assert result["count"] == 1, "rare counted frames instead of occupied days"
    assert [item["key"] for item in result["items"]] == [first]
    post(client, "/save", draft | {"token": result["token"]})
    assert len(plans) == 2
    for nodes in plans:
        visited = sum(
            n["Actual Loops"] * (n["Actual Rows"] + n.get("Rows Removed by Filter", 0))
            for n in nodes
            if n.get("Relation Name", "").startswith("frame_")
        )
        assert visited < 512, "rare scanned past the first matching frame"


def test_rare_daily_receipts(world: World) -> None:
    start = calls.SIX.replace(hour=23, minute=59, second=0)
    made = Recording("midnight", "EX-Radio", start, calls.CHANNEL)
    made.heard("dmr", 5, decoded={"type": "control"})
    for n in (20, 30, 60, 70):
        made.add("calls", "dmr", **calls.lamp(n, f"at-{n}", source="EX-321"))
    load(world, made)
    catch_up(world)
    client = world.browser()
    draft = {"name": "Daily", "when": "rare", "search": {"q": "kind:call"}}
    result = post(client, "/preview", draft)
    stored = keys(world)
    assert [item["key"] for item in result["items"]] == [
        stored[f"ex-lamp-at-{n}.mp3"] for n in (60, 20)
    ]
    post(client, "/save", draft | {"token": result["token"]})
    for n, day in enumerate((0, 1, 1)):
        later = Recording(f"later-{n}", "EX-Other", start + timedelta(days=day), calls.CHANNEL)
        for second in (61, 71):
            later.add("calls", "dmr", **calls.lamp(second, f"{n}-{second}", source="EX-322"))
        load(world, later)
        catch_up(world)
        unread = inbox(client)["Daily"]["unread"]
        if n == 0:
            assert unread is None
        else:
            assert unread["count"] == 1
            assert unread["items"][0]["key"] == keys(world)["ex-lamp-1-61.mp3"]


def test_rare_daily_word_and_reclassification(world: World) -> None:
    client = world.browser()
    draft = {"name": "Words", "when": "rare", "search": {"q": "lantern"}}
    post(client, "/save", preview(client, draft, 0))
    for version, protocol in enumerate(("dmr", "nxdn", "dmr"), start=1):
        made = Recording("changed", "EX-Radio", calls.SIX, calls.CHANNEL)
        for n, text in enumerate(("lamp", "green lantern", "blue lantern")):
            made.heard(protocol, 1 + n, decoded={"text": text})
        load(world, made, version=str(version))
        catch_up(world)
        [(key,)] = world.pg.execute("SELECT event_key FROM radio.event ORDER BY t OFFSET 1 LIMIT 1")
        result = post(client, "/preview", draft)
        assert [item["key"] for item in result["items"]] == [key]
        unread = inbox(client)["Words"]["unread"]
        assert unread["count"] == min(version, 2)
        assert {item["type"] for item in unread["items"]} == (
            {"dmr"} if version == 1 else {"dmr", "nxdn"}
        )


def test_rare_daily_legacy_and_snooze(world: World) -> None:
    load(world, calls.long(1))
    catch_up(world)
    client = world.browser()
    key = enable(client, 1, name="Daily", when="rare")
    # Restore the old receipt format, with an item anchor but no daily key.
    world.pg.execute("DELETE FROM viewer.alert_key WHERE follow=%s", (key,))
    world.pg.execute(
        "INSERT INTO viewer.alert_key(follow,ref) SELECT %s,key||recording::text FROM viewer.item",
        (key,),
    )
    assert world.pg.execute("SELECT count(*) FROM viewer.alert_key").fetchone() == (1,)
    for n, minutes in enumerate((None, 60, 0)):
        if minutes is not None:
            post(
                client,
                f"/{key}/snooze",
                {"revision": inbox(client)["Daily"]["revision"], "minutes": minutes},
            )
        made = Recording(
            f"more-{n}", "EX-Other", calls.SIX + timedelta(days=int(n > 0)), calls.CHANNEL
        )
        made.add("calls", "dmr", **calls.lamp(5, f"new-{n}", source="EX-111"))
        load(world, made)
        catch_up(world)
        assert inbox(client)["Daily"]["unread"] is None


def test_alert_archive_work_skips_common_days(world: World, monkeypatch) -> None:
    for day in range(4):
        made = Recording(f"day-{day}", "EX-Radio", calls.SIX + timedelta(days=day), calls.CHANNEL)
        made.heard("dmr", 1, decoded={"type": "control"})
        load(world, made)
    catch_up(world)
    world.pg.execute("""INSERT INTO radio.event(t,freq_hz,uid,event_key_bytes,recording_id,
            protocol_id,decoder_id,kind,checked)
        SELECT t+n*interval '1 ms',freq_hz,left(encode(k,'hex'),32)::uuid,k,recording_id,
            protocol_id,decoder_id,kind,checked FROM (SELECT * FROM radio.frame ORDER BY t DESC LIMIT 1) f
        CROSS JOIN (SELECT n,sha256(int8send(n)) k FROM generate_series(1,4096) n) keys""")
    world.pg.execute("ANALYZE radio.frame")
    plans = _alert_plans(monkeypatch)
    enable(world.browser(), 3, name="Rare", when="rare", search={"q": "kind:frame"})
    assert len(plans) == 2
    for nodes in plans:
        visited = sum(
            n["Actual Loops"] * (n["Actual Rows"] + n.get("Rows Removed by Filter", 0))
            for n in nodes
            if n.get("Relation Name", "").startswith("frame_")
        )
        assert visited < 512, "rare alert read frames on a common day"


def test_first_is_across_the_archive_and_one_report_per_transmission(world: World) -> None:
    client = world.browser()
    for when in ("identity", "group", "protocol"):
        enable(client, name=when, when=when)
    load(world, calls.recordings()[0])
    catch_up(world)
    found = inbox(client)
    assert found["group"]["unread"]["count"] == 2
    assert found["protocol"]["unread"]["count"] == 1
    assert found["protocol"]["unread"]["items"][0]["first"] == ["dmr"]
    assert found["group"]["unread"]["items"][-1]["first"] == [f"dmr-group {calls.GROUP}"]
    assert found["identity"]["unread"]["count"] == 3
    # An older recording changes the first recorded time, not whether a group was known.
    earlier = Recording("older", "EX-Other", calls.SIX - timedelta(hours=2), calls.CHANNEL)
    earlier.add("calls", "dmr", **calls.lamp(10, "back", source="EX-301"))
    load(world, earlier)
    catch_up(world)
    assert inbox(client) == found
    recent = Recording("recent", "EX-Other", calls.SIX + timedelta(hours=2), calls.CHANNEL)
    recent.add("calls", "dmr", **calls.lamp(10, "new", source="EX-999"))
    load(world, recent)
    catch_up(world)
    after = inbox(client)
    assert after["identity"]["unread"]["count"] == 4
    assert after["group"] == found["group"] and after["protocol"] == found["protocol"]
    preview(client, {"name": "First", "when": "group"}, 2)


def test_auto_tags_settle_before_alerts_and_rebuilds_keep_receipts(world: World) -> None:
    client = world.browser()
    save(client, DRAFT)
    enable(client, name="Tagged", search={"q": "tag:Review"})
    loaded = world.load("weather", ("rain", 10), ("sun", 20))
    catch_up(world)
    result = inbox(client)["Tagged"]["unread"]
    assert [one["key"] for one in result["items"]] == [loaded["rain"]]
    assert client.get(ROOT + "/count").json() == {"unread": 1}
    world.pg.execute("DELETE FROM viewer_derived.loaded")
    catch_up(world)
    assert inbox(client)["Tagged"]["unread"] == result


def test_alert_history_counts_days_before_filtering(world: World) -> None:
    for day in (0, 1, 2, 30, 31, 32, 33, 65):
        made = Recording(f"day-{day}", "EX-Radio", calls.SIX + timedelta(days=day), calls.CHANNEL)
        made.heard("dmr", 1, decoded={"type": "control"})
        made.add("calls", "dmr", **calls.lamp(10, f"day-{day}", source="EX-321"))
        load(world, made)
    catch_up(world)
    client = world.browser()
    # The first frame wins even when the search shows only calls. Day 30
    # still has three preceding days, including day zero, but day 65 has none.
    search = {"filter": {"kinds": ["call"]}}
    enable(client, 0, name="First", when="protocol", search=search)
    draft = {"name": "Rare", "when": "rare", "search": search}
    result = post(client, "/preview", draft)
    stored = keys(world)
    assert [item["key"] for item in result["items"]] == [
        stored[f"ex-lamp-day-{day}.mp3"] for day in (65, 2, 1, 0)
    ]
    post(client, "/save", draft | {"token": result["token"]})


def test_days_and_returning_devices(world: World) -> None:
    client = world.browser()
    for day in range(3):
        heard = Recording(f"day-{day}", "EX-Radio", calls.SIX + timedelta(days=day), calls.CHANNEL)
        heard.add("calls", "dmr", **calls.lamp(10, f"day-{day}", source="EX-321"))
        load(world, heard)
    catch_up(world)
    enable(client, 3, name="Rare", when="rare")
    enable(client, 2, name="Device", when="pause", minutes=60, search={"q": "id:dmr-radio::EX-321"})
    enable(
        client,
        2,
        name="Channel",
        when="pause",
        minutes=60,
        search={"filter": {"frequencies": [{"hz": calls.CHANNEL}]}},
    )
    today = Recording("today", "EX-Radio", calls.SIX + timedelta(days=3), calls.CHANNEL)
    today.add("calls", "dmr", **calls.lamp(5, "another", source="EX-321", channel=2))
    today.add("calls", "dmr", **calls.lamp(10, "repeat", source="EX-321", channel=2))
    load(world, today)
    catch_up(world)
    found = inbox(client)
    assert found["Rare"]["unread"] is None and found["Channel"]["unread"] is None
    assert found["Device"]["unread"]["count"] == 1
    assert found["Device"]["unread"]["items"][0]["key"] == keys(world)["ex-lamp-another.mp3"]
    later = Recording("later", "EX-Radio", calls.SIX + timedelta(days=40), calls.CHANNEL)
    later.add("calls", "dmr", **calls.lamp(10, "rare", source="EX-321"))
    load(world, later)
    catch_up(world)
    assert inbox(client)["Rare"]["unread"]["count"] == 1
    assert inbox(client)["Channel"]["unread"]["count"] == 1


def test_follow_unknown_family_on_a_replaced_recording(world: World) -> None:
    load(world, family(size=2))
    catch_up(world)
    client = world.browser()
    one = client.get("/api/v1/unknown").json()["items"][0]
    chosen = one["group"]
    source = {"key": one["key"], "recording": one["recording"]}
    preview(client, {"name": "From burst", "when": "similar", "source": source}, 2)
    enable(client, 2, name="Bursts", when="similar", group=chosen)
    load(world, family(size=4), version="2")
    catch_up(world)
    assert inbox(client)["Bursts"]["unread"]["count"] == 2


def test_tunings_and_a_large_load_have_one_summary(world: World) -> None:
    client = world.browser()
    enable(client, name="Pages", search={"q": "type:pocsag"})
    made = Recording("busy", "EX-Radio", calls.SIX, calls.CHANNEL)
    for second in range(1000):
        for offset in (0, 200):
            made.heard(
                "pocsag",
                second,
                snr_db=10 + offset / 100,
                frequency_hz=made.centre + offset,
                decoded={"address": "EX-321", "text": f"Page {second}"},
            )
    load(world, made)
    catch_up(world)
    result = inbox(client)["Pages"]["unread"]
    assert result["count"] == 1000 and len(result["items"]) == 5
    on(world, alerts.notify)
    assert inbox(client)["Pages"]["unread"] == result
    preview(client, {"name": "Page check", "search": {"q": "type:pocsag"}}, 1000)


def test_digest_survives_listener_outage(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    received = []

    class Listener(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            received.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            self.send_response(503 if len(received) == 1 else 204)
            self.end_headers()

    client = world.browser()
    key = enable(client, name="Pages", when="word", word="lantern")
    with HTTPServer(("127.0.0.1", 0), Listener) as server:
        listener = Thread(target=server.serve_forever, daemon=True)
        listener.start()
        try:
            url = f"http://127.0.0.1:{server.server_port}/digest"
            monkeypatch.setattr(jobs, "settings", replace(world.settings, alert_webhook=url))
            world.load("batch", ("paper lantern", 2), ("blue lantern", 3))
            catch_up(world)
            on(world, alerts.notify)
            row = world.pg.execute("""SELECT count,failures,due>now(),token IS NULL
                FROM viewer.alert_delivery""").fetchall()
            assert row == [(2, 1, True, True)]
            post(client, f"/{key}/off", {})
            on(world, alerts.deliver)
            assert len(received) == 1
            world.pg.execute("UPDATE viewer.alert_delivery SET due=now()")
            on(world, alerts.deliver)
            on(world, alerts.deliver)
        finally:
            server.shutdown()
            listener.join(5)
    assert received == [{"title": "airsweeper alerts", "count": 2, "link": "/#/alerts"}] * 2
    assert not world.pg.execute("SELECT FROM viewer.alert_delivery").fetchall()


def test_ntfy_and_json_targets_share_counts_not_content(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    received = []

    class Listener(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            body = self.rfile.read(int(self.headers["Content-Length"]))
            received.append((self.path, self.headers, body))
            self.send_response(204)
            self.end_headers()

    auth = world.folder / "header"
    auth.write_text("Example invented")
    auth.chmod(0o600)
    with HTTPServer(("127.0.0.1", 0), Listener) as server:
        url = f"http://127.0.0.1:{server.server_port}"
        with world.config.open("a") as file:
            file.write(f"""alert_webhook='{url}/digest'
[[viewer.alert_targets]]
url='{url}/topic'
ntfy_viewer='http://127.0.0.1:8090/'
authorization_file='header'
""")
        world.settings = resolve(config(world.config).viewer, world.folder)
        monkeypatch.setattr(jobs, "settings", world.settings)
        client = world.browser()
        enable(client, name="Private", when="word", word="lantern")
        world.load("batch", ("paper lantern", 1), ("blue lantern", 2))
        catch_up(world)
        listener = Thread(target=server.serve_forever, daemon=True)
        listener.start()
        try:
            on(world, alerts.notify)
            post(client, "/test", {})
            assert client.get(ROOT).json()["delivery"] == {"targets": 2, "queued": 2, "retrying": 0}
            on(world, alerts.deliver)
            assert client.get(ROOT).json()["delivery"]["queued"] == 0
        finally:
            server.shutdown()
            listener.join(5)
    assert [path for path, _, _ in received] == ["/digest", "/topic"] * 2
    for offset, count in [(0, 2), (2, 0)]:
        _, headers, payload = received[offset]
        assert "Authorization" not in headers and json.loads(payload)["count"] == count
        _, headers, payload = received[offset + 1]
        assert headers["Authorization"] == "Example invented"
        assert headers["Title"] == "airsweeper alerts" and headers["Priority"] == "3"
        assert headers["Click"] == "http://127.0.0.1:8090/#/alerts"
        assert payload == f"Alert matches: {count}".encode()


def test_enqueue_failure_preserves_pending_matches(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent = []
    url = "http://127.0.0.1/digest"
    monkeypatch.setattr(jobs, "settings", replace(world.settings, alert_webhook=url))
    monkeypatch.setattr(alerts.webhook, "send", lambda url, count, path: sent.append(count))
    enable(world.browser(), name="Pages", when="word", word="lantern")
    world.load("batch", ("red lantern", 1), ("green lantern", 2))
    catch_up(world)
    world.pg.execute("ALTER TABLE viewer.alert_delivery ADD CONSTRAINT refuse CHECK (false)")
    with pytest.raises(CheckViolation):
        on(world, alerts.notify)
    assert not sent
    assert world.pg.execute("SELECT pending FROM viewer.follow").fetchall() == [(2,)]
    world.pg.execute("ALTER TABLE viewer.alert_delivery DROP CONSTRAINT refuse")
    on(world, alerts.notify)
    on(world, alerts.notify)
    assert sent == [2]
    assert world.pg.execute("SELECT pending FROM viewer.follow").fetchall() == [(0,)]
    assert not world.pg.execute("SELECT FROM viewer.alert_delivery").fetchall()


def test_worker_recovers_a_digest_without_new_matches(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    url = "http://127.0.0.1/digest"
    settings = replace(world.settings, alert_webhook=url)
    monkeypatch.setattr(jobs, "settings", settings)
    # Run the registered delivery check alone, without the inbox or other refresh work.
    monkeypatch.setattr(jobs, "TICKS", [pair for pair in jobs.TICKS if pair[1] is alerts.deliver])
    world.pg.execute(
        "INSERT INTO viewer.alert_delivery(target,count) VALUES(%s,5)",
        (alert_delivery.target(url),),
    )
    sent = []

    async def run(db: Database) -> None:
        loop = asyncio.get_running_loop()
        lanes = worker._Lanes(settings)

        def accept(destination: str, count: int, path: str) -> None:
            sent.append((destination, count, path))
            loop.call_soon_threadsafe(lanes.stop.set)

        monkeypatch.setattr(alerts.webhook, "send", accept)
        await asyncio.wait_for(lanes.ticks(db), 5)

    on(world, run)
    assert sent == [(url, 5, "/#/alerts")]
    assert not world.pg.execute("SELECT FROM viewer.alert_delivery").fetchall()


def test_expired_delivery_cannot_clear_another_lease(world: World) -> None:
    target = alert_delivery.target("http://127.0.0.1/digest")
    other = alert_delivery.target("http://127.0.0.1/other")
    world.pg.execute("INSERT INTO viewer.alert_delivery(target,count) VALUES(%s,3)", (target,))
    assert on(world, lambda db: alerts._claim(db, other)) is None
    first = on(world, lambda db: alerts._claim(db, target))
    assert first.count == 3
    assert on(world, lambda db: alerts._claim(db, target)) is None
    world.pg.execute("UPDATE viewer.alert_delivery SET due=now()")
    second = on(world, lambda db: alerts._claim(db, target))
    assert second.count == 3 and second.token != first.token
    on(world, lambda db: alerts._finish(db, first.token, timedelta(seconds=100)))
    on(world, lambda db: alerts._finish(db, first.token, None))
    assert world.pg.execute("SELECT token,failures FROM viewer.alert_delivery").fetchall() == [
        (second.token, 0)
    ]
    on(world, lambda db: alerts._finish(db, second.token, None))
    assert not world.pg.execute("SELECT FROM viewer.alert_delivery").fetchall()


def test_local_digest_contains_no_user_or_message_text(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent = []

    class Listener(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            sent.append(
                (self.path, json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            )
            self.send_response(204)
            self.end_headers()

    client = world.browser()
    enable(client, name="Unshared name", when="word", word="lantern")
    monkeypatch.setattr(jobs, "settings", world.settings)
    world.load("before", ("lantern", 1))
    catch_up(world)
    with HTTPServer(("127.0.0.1", 0), Listener) as server:
        listener = Thread(target=server.serve_forever, daemon=True)
        listener.start()
        try:
            with world.config.open("a") as file:
                file.write(f"alert_webhook='http://127.0.0.1:{server.server_port}/digest'\n")
            monkeypatch.setattr(
                jobs, "settings", resolve(config(world.config).viewer, world.folder)
            )
            world.load("batch", ("paper lantern", 2), ("blue lantern", 3))
            world.load("newer", ("green lantern", 4))
            catch_up(world)
            on(world, alerts.notify)
            on(world, alerts.notify)
        finally:
            server.shutdown()
            listener.join(5)
    assert sent == [("/digest", {"title": "airsweeper alerts", "count": 3, "link": "/#/alerts"})]
    assert inbox(client)["Unshared name"]["unread"]["count"] == 4
