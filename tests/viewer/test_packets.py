"""Packet list controls against a disposable search copy with invented reports."""

from typing import Any

import pytest
from starlette.testclient import TestClient

from tests.viewer import data
from tests.viewer.test_edits import World, change, world
from tests.viewer.test_refresh import load

__all__ = ["world"]
pytest_plugins = ["tests.test_listen_search"]


def ask(client: TestClient, count: bool = False, /, **filters: Any) -> dict:
    suffix = "/count" if count else ""
    response = client.get(f"/api/v1/packets{suffix}", params=filters)
    assert response.status_code == 200, response.text
    return response.json()


def test_packet_projection_and_filters(world: World) -> None:
    first = data.Recording("packet-first", "EX-First", data.EMPTY_HOUR, data.SENSOR)
    second = data.Recording("packet-second", "EX-Second", data.EMPTY_HOUR, data.SENSOR)
    first.heard("lora", 10, snr_db=0, decoded={
        "type": "PHY frame", "factor": 7, "payload_crc_present": True, "payload_checked": True,
        "text": "Example packet body", "frame_hex": "aabbccddeeff",
        "arbitrary": "Example unlisted field",
    })  # fmt: skip
    second.heard("lora", 12, snr_db=18, channel=2, decoded={
        "type": "PHY header", "factor": 8, "protected": True,
        "payload_crc_present": True, "payload_checked": False,
    })  # fmt: skip
    second.heard("lora", 16, snr_db=9, channel=2, decoded={"type": "PHY header"})
    load(world, first)
    load(world, second)
    client = world.browser()

    clear = ask(client, type="lora", sort="oldest")["items"][0]
    assert clear.get("freq_hz") == 433_000_000, "Packet list omitted the observed frequency"
    assert clear["snr_db"] == 0
    assert clear["receiver"] == "EX-First"
    assert clear["decoded_summary"] == {"type": "PHY frame", "factor": 7}
    assert not any(
        text in str(clear) for text in ("Example packet body", "aabbccddeeff", "unlisted")
    )
    change(client, "tag", True, clear["key"], tag="EX-Marked")

    newest, sealed, _ = ask(client, type="lora")["items"]
    assert sealed["encrypted"] and sealed["decoded_summary"] == {}
    assert sealed["snr_db"] == 18
    for filters, want in (
        ({"freq": 433_000_000, "receiver": "EX-First", "payload_checked": "true"}, [clear]),
        ({"receiver": "EX-Second", "encrypted": "true", "payload_checked": "false"}, [sealed]),
        ({"payload_checked": "unknown", "encrypted": "false"}, [newest]),
        ({"tag": "EX-Marked", "encrypted": "false"}, [clear]),
        ({"tag": "EX-Missing"}, []),
        ({"freq": 433_025_000}, [newest, sealed]),
    ):
        assert ask(client, type="lora", **filters)["items"] == want
        assert ask(client, True, type="lora", **filters) == {
            "count": len(want), "complete": True,
        }  # fmt: skip
    for bad in (
        {"sort": "random"},
        {"freq": "1.5"},
        {"encrypted": "yes"},
        {"payload_checked": "maybe"},
    ):
        assert client.get("/api/v1/packets", params=bad).status_code == 400


@pytest.mark.parametrize("sort", ["newest", "oldest", "frequency", "strongest"])
def test_packet_sorted_pages_hold_their_place(world: World, sort: str) -> None:
    r = data.Recording("packet-ties", "EX-Receiver", data.EMPTY_HOUR, data.SENSOR)
    r.heard("ax25", 1, channel=1, decoded={"address": "EX-Unmeasured"})
    r.heard("ax25", 2, snr_db=15, channel=2, decoded={"address": "EX-Strong"})
    # Same timestamp, channel and SNR. The source keys still decide a stable order.
    for index in range(62):
        r.heard("ax25", 3, snr_db=5, event_index=index, decoded={"address": f"EX-Tie-{index}"})
    r.heard("ax25", 4, snr_db=-1, channel=1, decoded={"address": "EX-Latest"})
    load(world, r)
    client = world.browser()
    filters = {"type": "ax25", "sort": sort}
    first = ask(client, **filters)
    assert len(first["items"]) == 60 and first["after"] == first["next"] and first["after"]
    if sort != "newest":  # Legacy newest-first links predate filter-bound continuations.
        reply = client.get("/api/v1/packets", params=filters | {
            "after": first["after"], "freq": 433_000_000,
        })  # fmt: skip
        assert reply.status_code == 410, "Packet continuation accepted a different filter"

    later = data.Recording("packet-arrival", "EX-Other", data.EMPTY_HOUR, data.SENSOR)
    later.heard("ax25", 3, snr_db=5, decoded={"address": "EX-Arrival"})
    load(world, later)
    last = ask(client, **filters, after=first["after"])
    assert last["after"] is None
    rows = first["items"] + last["items"]
    addresses = [row["address"] for row in rows]
    assert len(addresses) == 65 and set(addresses) == {
        "EX-Unmeasured", "EX-Strong", "EX-Latest", *(f"EX-Tie-{index}" for index in range(62)),
    }  # fmt: skip
    edges = {
        "newest": ("EX-Latest", "EX-Unmeasured"),
        "oldest": ("EX-Unmeasured", "EX-Latest"),
        "frequency": (None, "EX-Strong"),
        "strongest": ("EX-Strong", "EX-Unmeasured"),
    }
    start, end = edges[sort]
    assert addresses[-1] == end
    assert addresses[0] == start if start else addresses[0].startswith("EX-Tie-")
    if sort == "frequency":
        assert [r["freq_hz"] for r in rows] == [433_000_000] * 62 + [433_012_500] * 2 + [
            433_025_000
        ]
    if sort == "strongest":
        assert [r["snr_db"] for r in rows] == [15] + [5] * 62 + [-1, None]
