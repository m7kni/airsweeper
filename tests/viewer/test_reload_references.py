"""Keep viewer decisions across replacement loads of invented recordings."""

from __future__ import annotations

from dataclasses import replace

import pytest

from airsweeper.viewer import jobs
from airsweeper.viewer.refresh import alerts
from tests.viewer.data import Recording, calls
from tests.viewer.test_alerts import enable, inbox, post
from tests.viewer.test_calls import keys
from tests.viewer.test_edits import World, change, world
from tests.viewer.test_follows import GROUP, follow
from tests.viewer.test_receptions import _choose, _read
from tests.viewer.test_refresh import catch_up, load, on

pytest_plugins = ["tests.test_listen_search"]
__all__ = ["world"]


def receive(world: World, n: int = 1, shift: float = 0, *, extra: bool = False) -> dict[str, str]:
    name = f"reloaded-{n}"
    recording = Recording(name, f"EX-Radio-{n}", calls.SIX, calls.CHANNEL)
    recording.add("calls", "dmr", **calls.lamp(10 + shift, name, source="EX-302", snr_db=n + 10))
    if extra:
        recording.add("calls", "dmr", **calls.lamp(25, "different", source="EX-302"))
    load(world, recording, version=str(shift))
    return {"key": keys(world)[f"ex-lamp-{name}.mp3"], "recording": recording.source["uid"][:32]}


def test_reload_preserves_follow_seen(world: World) -> None:
    before = receive(world)
    catch_up(world)
    client = world.browser()
    path = follow(client, GROUP)
    original = client.get(path).json()
    assert [item["key"] for item in original["items"]] == [before["key"]]
    reply = client.post(path + "/seen", json={"marker": original["marker"]})
    assert reply.status_code == 200, reply.text

    shifted = receive(world, shift=0.05)
    assert shifted["key"] != before["key"]
    catch_up(world)
    report = client.get(path).json()
    assert report["items"] == [], "Reloaded call returned to Following"
    assert report["unseen_calls"] == 0

    receive(world, shift=0.1, extra=True)
    catch_up(world)
    report = client.get(path).json()
    assert [item["key"] for item in report["items"]] == [keys(world)["ex-lamp-different.mp3"]]


def test_reload_suppresses_baseline_alert(world: World) -> None:
    before = receive(world)
    catch_up(world)
    client = world.browser()
    enable(client, count=1, name="Baseline", search={"q": "kind:call"})

    shifted = receive(world, shift=0.05)
    assert shifted["key"] != before["key"]
    catch_up(world)
    assert inbox(client)["Baseline"]["unread"] is None, "Reloaded baseline triggered an alert"


def test_reload_preserves_alert_delivery(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    sent = []
    monkeypatch.setattr(
        jobs, "settings", replace(world.settings, alert_webhook="http://127.0.0.1/digest")
    )
    monkeypatch.setattr(alerts.webhook, "send", lambda url, count, path: sent.append(count))
    client = world.browser()
    key = enable(client, name="Reload", search={"q": "kind:call"})
    before = receive(world)
    catch_up(world)
    assert inbox(client)["Reload"]["unread"]["items"][0]["key"] == before["key"]
    on(world, alerts.notify)
    assert sent == [1]

    shifted = receive(world, shift=0.05)
    assert shifted["key"] != before["key"]
    catch_up(world)
    on(world, alerts.notify)
    unread = inbox(client)["Reload"]["unread"]
    assert unread["count"] == 1, "Reloaded unread call was counted twice"
    assert [item["key"] for item in unread["items"]] == [shifted["key"]]
    assert sent == [1]
    receipts = world.pg.execute(
        "SELECT key,counted,waiting FROM viewer.alert_call WHERE follow=%s", (key,)
    ).fetchall()
    assert receipts == [(shifted["key"], True, False)]
    post(client, f"/{key}/seen", {"marker": unread["marker"]})

    receive(world, shift=0.1)
    catch_up(world)
    on(world, alerts.notify)
    assert inbox(client)["Reload"]["unread"] is None
    assert sent == [1]


@pytest.mark.parametrize("separate", [False, True])
def test_reload_and_third_copy_preserve_reception_choice(world: World, separate: bool) -> None:
    first, second = receive(world), receive(world, 2)
    catch_up(world)
    client = world.browser()
    pair = _read(client, first)
    assert len(pair["items"]) == 2 and not pair["decided"]
    _choose(client, pair["items"], "separate" if separate else first)

    shifted = receive(world, shift=0.05)
    assert shifted["key"] != first["key"]
    catch_up(world)
    after = _read(client, second)
    assert after["decided"], "Shifted key lost the reception choice"
    assert after["transmissions"] == (2 if separate else 1)

    third = receive(world, 3)
    catch_up(world)
    grown = _read(client, third)
    # Separation applies to the full set; a preference follows the chosen copy.
    assert grown["decided"] is not separate
    assert grown["transmissions"] == 1
    preferred = [item["key"] for item in grown["items"] if item["preferred"]]
    assert preferred == [third["key"] if separate else shifted["key"]]
    _choose(client, grown["items"], "reset")
    reset = _read(client, third)
    assert not reset["decided"] and reset["transmissions"] == 1


def test_reload_keeps_an_unlisted_alert_and_its_preferred_copy(world: World) -> None:
    client = world.browser()
    path = follow(client, GROUP)
    key = path.rsplit("/", 1)[1]
    assert enable(client, follow=key) == key
    first = receive(world)
    catch_up(world)
    report = client.get(path)
    assert report.status_code == 200, report.text
    marked = client.post(path + "/seen", json={"marker": report.json()["marker"]})
    assert marked.status_code == 200, marked.text
    assert client.delete(path).status_code == 200
    assert client.get(path).status_code == 404

    # First move the only copy, so a peer's receipt cannot hide a double count.
    shifted = receive(world, shift=0.04)
    assert shifted["key"] != first["key"]
    catch_up(world)
    state = inbox(client)["Lamp"]
    assert state["enabled"] and not state["listed"]
    assert state["unread"]["count"] == 1
    assert [item["key"] for item in state["unread"]["items"]] == [shifted["key"]]

    second = receive(world, 2)
    catch_up(world)
    _choose(client, _read(client, second)["items"], shifted)
    moved = receive(world, shift=0.08)
    assert moved["key"] != shifted["key"]
    catch_up(world)
    third = receive(world, 3)
    catch_up(world)
    on(world, alerts.notify)

    found = _read(client, third)
    assert found["recordings"] == 3 and found["decided"]
    assert [item["key"] for item in found["items"] if item["preferred"]] == [moved["key"]]
    after = inbox(client)["Lamp"]
    assert after["enabled"] and not after["listed"]
    assert after["unread"]["count"] == 1
    assert [item["key"] for item in after["unread"]["items"]] == [moved["key"]]
    assert (
        world.pg.execute("SELECT key FROM viewer.follow_seen WHERE follow=%s", (key,)).fetchall()
        == []
    )


@pytest.mark.parametrize("write", ["seen", "alert"])
def test_receipt_before_refresh_keeps_reload_history(world: World, write: str) -> None:
    client = world.browser()
    alert = enable(client, name="Existing", search={"q": "kind:call"})
    first = receive(world)
    catch_up(world)
    assert inbox(client)["Existing"]["unread"]["items"][0]["key"] == first["key"]
    change(client, "note", "Keep this note", first["key"])
    second = receive(world, 2)
    catch_up(world)
    _choose(client, _read(client, second)["items"], first)

    shifted = receive(world, shift=0.05)
    assert shifted["key"] != first["key"]
    # The importer has published the replacement, but refresh has not seen it.
    if write == "seen":
        path = follow(client, GROUP)
        report = client.get(path)
        assert report.status_code == 200, report.text
        assert shifted["key"] in {item["key"] for item in report.json()["items"]}
        marked = client.post(path + "/seen", json={"marker": report.json()["marker"]})
        assert marked.status_code == 200, marked.text
    else:
        enable(client, count=2, name="Baseline", search={"q": "kind:call"})

    catch_up(world)
    notes = world.pg.execute(
        "SELECT key,text FROM viewer.note WHERE recording=%s", (shifted["recording"],)
    ).fetchall()
    assert notes == [(shifted["key"], "Keep this note")], "An early receipt orphaned the note"
    copies = _read(client, second)
    assert copies["decided"]
    assert [item["key"] for item in copies["items"] if item["preferred"]] == [shifted["key"]]
    keys_seen = world.pg.execute(
        "SELECT ref FROM viewer.alert_key WHERE follow=%s", (alert,)
    ).fetchall()
    assert any(ref.startswith(shifted["key"]) for (ref,) in keys_seen)
    assert not any(ref.startswith(first["key"]) for (ref,) in keys_seen)
    unread = inbox(client)["Existing"]["unread"]
    assert unread["count"] == 1
    assert [item["key"] for item in unread["items"]] == [shifted["key"]]
    if write == "seen":
        assert client.get(path).json()["items"] == []
    else:
        assert inbox(client)["Baseline"]["unread"] is None
