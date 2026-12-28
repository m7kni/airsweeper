"""Invented imports through the alert preview, worker and shared inbox."""

import json
from dataclasses import replace
from datetime import timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Thread

import pytest
from starlette.testclient import TestClient

from airsweeper.config import load as config
from airsweeper.harvest import replica
from airsweeper.viewer import jobs
from airsweeper.viewer.refresh import alerts, search_items
from airsweeper.viewer.settings import resolve
from tests.viewer.data import Recording, calls
from tests.viewer.test_calls import group, keys
from tests.viewer.test_edits import World, world
from tests.viewer.test_follows import GROUP, follow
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
    preview(client, {"name": "Public", "search": {"q": "EX-303"}}, 1)
    post(
        client, "/" + path.split("/")[-1] + "/seen", {"marker": before["Lamp"]["unread"]["marker"]}
    )
    assert client.get(path).json()["calls"] == 4
    assert client.delete(ROOT + "/" + path.split("/")[-1]).status_code == 200
    assert "Lamp" not in inbox(client) and client.get(path).status_code == 200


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
    preview(client, {"name": "Page check", "search": {"q": "type:pocsag"}}, 1000)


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
    assert sent == [("/digest", {"title": "airwaves alerts", "count": 3, "link": "/#/alerts"})]
    assert inbox(client)["Unshared name"]["unread"]["count"] == 4
