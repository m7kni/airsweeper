"""Related sequence inspector and burst grouping fields from synthetic rows."""

from __future__ import annotations

import hashlib
import json
from datetime import timedelta
from typing import Any

import pytest
from psycopg import AsyncCursor

from tests.viewer import data
from tests.viewer.test_edits import World, world
from tests.viewer.test_refresh import load

pytest_plugins = ["tests.test_listen_search"]
__all__ = ["world"]


def _keys(world: World, receiver: str, protocol: str) -> list[tuple[str, str, str]]:
    rows = world.pg.execute(
        """SELECT e.event_key,r.uid,e.t FROM radio.event e
        JOIN radio.recording r ON r.id=e.recording_id
        JOIN radio.protocol p ON p.id=e.protocol_id
        WHERE r.radio=%s AND p.name=%s ORDER BY e.t,e.uid""",
        (receiver, protocol),
    ).fetchall()
    return [(key, uid.hex, t.isoformat()) for key, uid, t in rows]


def _item(client, key: str, uid: str) -> dict:
    reply = client.get(f"/api/v1/items/{key}", params={"recording": uid})
    assert reply.status_code == 200, reply.text
    return reply.json()


def test_packet_id_sequence_lists_hops_and_flags_gaps(world: World) -> None:
    rec = data.Recording("sequence-mesh", "EX-Seq-Mesh", data.EMPTY_HOUR, data.SENSOR)
    party = [
        {"scheme": "meshtastic", "value": "EX-MS1", "role": "sender"},
        {"scheme": "meshtastic", "value": "EX-MS2", "role": "receiver"},
    ]
    other = [{"scheme": "meshtastic", "value": "EX-OTHER", "role": "sender"}]
    for second, hop_limit, raw, snr, measurement, extra in (
        (10, 4, "aabbccdd", 10, 20.0, {"old_only": "gone"}),
        (11.2, 3, "aabbccde", 16, 22.5, {"new_only": "added"}),
        (12.4, 1, "aabbccdf", 12, 21.0, {}),
    ):
        rec.heard(
            "meshtastic", second, snr_db=snr,
            decoded={
                "type": "PHY frame", "source": "EX-MS1", "destination": "EX-MS2",
                "packet_id": 7, "hop_start": 4, "hop_limit": hop_limit,
                "portnum": 3, "frame_hex": raw, **extra,
            },
            parties=party,
            measurements=[{"name": "temperature_C", "unit": "°C", "value": measurement}],
        )  # fmt: skip
    # The same packet id from another device must not join this device's sequence.
    rec.heard(
        "meshtastic", 11.5, snr_db=30,
        decoded={
            "type": "PHY frame", "source": "EX-OTHER", "destination": "EX-MS2",
            "packet_id": 7, "hop_start": 4, "hop_limit": 2, "frame_hex": "11223344",
        },
        parties=other,
    )  # fmt: skip
    rec.heard("meshtastic", 40, decoded={"type": "PHY frame", "source": "EX-PLAIN"})
    load(world, rec)
    client = world.browser()
    keys = _keys(world, "EX-Seq-Mesh", "meshtastic")
    assert len(keys) == 5
    hop1, hop2, other_key, hop4, plain = keys

    first = _item(client, hop1[0], hop1[1])
    sequence = first["sequence"]
    assert sequence["field"] == "packet_id"
    assert sequence["label"] == "Packet ID"
    assert sequence["value"] == 7
    assert sequence["position_label"] == "Hop"
    assert sequence["window_seconds"] == 60
    assert [entry["position"] for entry in sequence["entries"]] == [1, 2, 4]
    assert [entry["key"] for entry in sequence["entries"]] == [hop1[0], hop2[0], hop4[0]]
    assert [entry["current"] for entry in sequence["entries"]] == [True, False, False]
    assert other_key[0] not in [entry["key"] for entry in sequence["entries"]]
    assert sequence["gaps"] == [{"after": 2, "before": 4, "missing": [3]}]

    second = _item(client, hop2[0], hop2[1])
    assert [entry["current"] for entry in second["sequence"]["entries"]] == [False, True, False]
    assert _item(client, plain[0], plain[1])["sequence"] is None

    # Both list projections expose the burst identity and raw digest.
    packets = client.get("/api/v1/packets", params={"type": "meshtastic", "sort": "oldest"}).json()[
        "items"
    ]
    assert len(packets) == 5
    by_key = {row["key"]: row for row in packets}
    assert by_key[hop1[0]]["primary_party"] == "meshtastic::EX-MS1"
    assert by_key[hop1[0]]["raw_hash"] == hashlib.sha256(bytes.fromhex("aabbccdd")).hexdigest()
    assert by_key[plain[0]]["primary_party"] is None
    assert by_key[plain[0]]["raw_hash"] is None
    searched = client.get(
        "/api/v1/search",
        params={"filter": '{"types":["meshtastic"],"routine":true}', "limit": 10},
    ).json()["items"]
    found = {row["key"]: row for row in searched}
    assert found[hop1[0]]["primary_party"] == "meshtastic::EX-MS1"
    assert found[hop1[0]]["raw_hash"] == hashlib.sha256(bytes.fromhex("aabbccdd")).hexdigest()
    assert {one["role"] for one in found[hop1[0]]["identities"]} == {"sender", "receiver"}


def test_previous_packet_filter_scopes_to_primary_device_role(world: World) -> None:
    rec = data.Recording("previous-primary", "EX-Prev-Mesh", data.EMPTY_HOUR, data.SENSOR)
    forward = [
        {"scheme": "meshtastic", "value": "EX-A", "role": "sender"},
        {"scheme": "meshtastic", "value": "EX-B", "role": "receiver"},
    ]
    reverse = [
        {"scheme": "meshtastic", "value": "EX-B", "role": "sender"},
        {"scheme": "meshtastic", "value": "EX-A", "role": "receiver"},
    ]
    for second, parties, source, destination in (
        (10, forward, "EX-A", "EX-B"),
        (11, reverse, "EX-B", "EX-A"),
        (12, forward, "EX-A", "EX-B"),
    ):
        rec.heard(
            "meshtastic", second, snr_db=10,
            decoded={"type": "PHY frame", "source": source, "destination": destination,
                     "packet_id": second, "frame_hex": "aabbccdd"},
            parties=parties,
        )  # fmt: skip
    load(world, rec)
    client = world.browser()
    keys = _keys(world, "EX-Prev-Mesh", "meshtastic")
    assert len(keys) == 3
    earlier, between, current = keys
    ask = {"to": current[2], "routine": True, "identities": [{"id": "meshtastic::EX-A"}]}
    everything = client.get(
        "/api/v1/search",
        params={"filter": json.dumps(ask), "sort": "newest", "limit": 5},
    ).json()["items"]
    assert [row["key"] for row in everything] == [between[0], earlier[0]]
    scoped = client.get(
        "/api/v1/search",
        params={
            "filter": json.dumps(
                {
                    **ask,
                    "roles": ["device", "sender", "source", "address-0", "address-1", "address-2"],
                }
            ),
            "sort": "newest",
            "limit": 5,
        },
    ).json()["items"]
    assert [row["key"] for row in scoped] == [earlier[0]]
    assert scoped[0]["primary_party"] == "meshtastic::EX-A"


def test_counter_and_fcnt_sequences_flag_missing_steps(world: World) -> None:
    counter = data.Recording("sequence-counter", "EX-Seq-Counter", data.EMPTY_HOUR, data.SENSOR)
    party = [{"scheme": "bidcos", "value": "EX-CTR", "role": "device"}]
    for second, value in ((1, 1), (2, 2), (4, 4)):
        counter.heard(
            "e9ca", second,
            decoded={"subtype": "sensor_data", "counter": value, "source": "EX-CTR"},
            parties=party,
        )  # fmt: skip
    load(world, counter)
    client = world.browser()
    keys = _keys(world, "EX-Seq-Counter", "e9ca")
    assert len(keys) == 3
    found = _item(client, keys[0][0], keys[0][1])["sequence"]
    assert (found["field"], found["position_label"]) == ("counter", "Counter")
    assert [entry["position"] for entry in found["entries"]] == [1, 2, 4]
    assert found["gaps"] == [{"after": 2, "before": 4, "missing": [3]}]

    fcnt = data.Recording("sequence-fcnt", "EX-Seq-Fcnt", data.EMPTY_HOUR, data.SENSOR)
    device = [{"scheme": "lorawan", "value": "EX-LW", "role": "device"}]
    for second, value in ((1, 5), (2, 6), (4, 8)):
        fcnt.heard(
            "lorawan", second,
            decoded={"device_address": "EX-LW", "fcnt": value, "frame_hex": f"aabb0{value}"},
            parties=device,
        )  # fmt: skip
    load(world, fcnt)
    keys = _keys(world, "EX-Seq-Fcnt", "lorawan")
    assert len(keys) == 3
    found = _item(client, keys[0][0], keys[0][1])["sequence"]
    assert (found["field"], found["position_label"]) == ("fcnt", "Frame counter")
    assert [entry["position"] for entry in found["entries"]] == [5, 6, 8]
    assert found["gaps"] == [{"after": 6, "before": 8, "missing": [7]}]


def test_counter_sequence_handles_rollover_and_resets(world: World) -> None:
    wrap = data.Recording("sequence-orbcomm-wrap", "EX-Seq-Orb-Wrap", data.EMPTY_HOUR, data.SENSOR)
    for second, value in ((1, 14), (2, 15), (3, 0), (4, 1)):
        wrap.heard(
            "orbcomm", second,
            decoded={"variant": "sync", "satellite": 5, "gateway": 5, "frame_counter": value},
        )  # fmt: skip
    load(world, wrap)
    client = world.browser()
    keys = _keys(world, "EX-Seq-Orb-Wrap", "orbcomm")
    assert len(keys) == 4
    found = _item(client, keys[0][0], keys[0][1])["sequence"]
    assert (found["field"], found["position_label"]) == ("frame_counter", "Frame counter")
    assert [entry["position"] for entry in found["entries"]] == [14, 15, 0, 1]
    assert found["gaps"] == []

    missing = data.Recording(
        "sequence-orbcomm-missing",
        "EX-Seq-Orb-Missing",
        data.EMPTY_HOUR + timedelta(minutes=10),
        data.SENSOR,
    )
    for second, value in ((1, 14), (2, 15), (3, 1)):
        missing.heard(
            "orbcomm", second,
            decoded={"variant": "sync", "satellite": 5, "gateway": 5, "frame_counter": value},
        )  # fmt: skip
    load(world, missing)
    keys = _keys(world, "EX-Seq-Orb-Missing", "orbcomm")
    assert len(keys) == 3
    found = _item(client, keys[0][0], keys[0][1])["sequence"]
    assert [entry["position"] for entry in found["entries"]] == [14, 15, 1]
    assert found["gaps"] == [{"after": 15, "before": 1, "missing": [0]}]

    reset = data.Recording(
        "sequence-counter-reset", "EX-Seq-Counter-Reset", data.EMPTY_HOUR, data.SENSOR
    )
    party = [{"scheme": "bidcos", "value": "EX-CTR-R", "role": "device"}]
    for second, value in ((1, 10), (2, 11), (4, 1), (5, 2)):
        reset.heard(
            "e9ca", second,
            decoded={"subtype": "sensor_data", "counter": value, "source": "EX-CTR-R"},
            parties=party,
        )  # fmt: skip
    load(world, reset)
    keys = _keys(world, "EX-Seq-Counter-Reset", "e9ca")
    assert len(keys) == 4
    found = _item(client, keys[0][0], keys[0][1])["sequence"]
    assert [entry["position"] for entry in found["entries"]] == [10, 11, 1, 2]
    assert found["gaps"] == []


def test_orbcomm_counter_sequences_scope_to_satellite_and_channel(world: World) -> None:
    rec = data.Recording(
        "sequence-orbcomm-streams", "EX-Seq-Orb-Streams", data.EMPTY_HOUR, data.SENSOR
    )
    for second, satellite, channel, value in (
        (1, 5, 137_000_000, 1),
        (2, 5, 137_002_500, 4),
        (3, 9, 137_000_000, 7),
    ):
        rec.heard(
            "orbcomm", second,
            decoded={
                "variant": "sync", "satellite": satellite, "gateway": satellite,
                "channel_hz": channel, "frame_counter": value,
            },
        )  # fmt: skip
    load(world, rec)
    client = world.browser()
    keys = _keys(world, "EX-Seq-Orb-Streams", "orbcomm")
    assert len(keys) == 3
    # A different satellite or channel is a separate stream, so counters 1, 4 and 7 must not
    # merge into one sequence with missing 2, 3, 5 and 6.
    for key, uid, _ in keys:
        assert _item(client, key, uid)["sequence"] is None

    gap = data.Recording(
        "sequence-orbcomm-stream-gap",
        "EX-Seq-Orb-Stream-Gap",
        data.EMPTY_HOUR + timedelta(minutes=10),
        data.SENSOR,
    )
    for second, value in ((1, 1), (2, 4)):
        gap.heard(
            "orbcomm", second,
            decoded={
                "variant": "sync", "satellite": 5, "gateway": 5,
                "channel_hz": 137_000_000, "frame_counter": value,
            },
        )  # fmt: skip
    load(world, gap)
    keys = _keys(world, "EX-Seq-Orb-Stream-Gap", "orbcomm")
    assert len(keys) == 2
    found = _item(client, keys[0][0], keys[0][1])["sequence"]
    assert found is not None
    assert [entry["position"] for entry in found["entries"]] == [1, 4]
    assert found["gaps"] == [{"after": 1, "before": 4, "missing": [2, 3]}]


def test_x3d_msg_id_sequence_loads_candidate_parties(world: World) -> None:
    rec = data.Recording("sequence-x3d-party", "EX-Seq-X3D", data.EMPTY_HOUR, data.SENSOR)
    first_party = [{"scheme": "rtl433/DeltaDore-X3D", "value": "EX-X3D-A", "role": "device"}]
    other_party = [{"scheme": "rtl433/DeltaDore-X3D", "value": "EX-X3D-B", "role": "device"}]
    for second, party, msg_no in ((1, first_party, 1), (2, first_party, 2), (1.5, other_party, 3)):
        rec.heard(
            "x3d", second,
            decoded={
                "type": "Standard", "model": "DeltaDore-X3D", "subtype": "Standard",
                "msg_id": 7, "msg_no": msg_no, "frame_hex": "aabbccdd",
            },
            parties=party,
        )  # fmt: skip
    load(world, rec)
    client = world.browser()
    keys = _keys(world, "EX-Seq-X3D", "x3d")
    assert len(keys) == 3
    first, other, second = keys
    found = _item(client, first[0], first[1])["sequence"]
    assert found is not None
    assert found["field"] == "msg_id"
    assert found["value"] == 7
    assert [entry["key"] for entry in found["entries"]] == [first[0], second[0]]
    assert [entry["current"] for entry in found["entries"]] == [True, False]
    assert other[0] not in [entry["key"] for entry in found["entries"]]


def test_device_sequence_ignores_nearby_frames_from_other_devices(world: World) -> None:
    rec = data.Recording("sequence-crowded", "EX-Seq-Crowded", data.EMPTY_HOUR, data.SENSOR)
    party = [{"scheme": "bidcos", "value": "EX-CTR-A", "role": "device"}]
    other_party = [{"scheme": "bidcos", "value": "EX-CTR-B", "role": "device"}]
    rec.heard(
        "e9ca", 10,
        decoded={"subtype": "sensor_data", "counter": 1, "source": "EX-CTR-A"},
        parties=party,
    )  # fmt: skip
    # More than the sequence limit of nearer frames from another device must not crowd out the
    # selected device's neighbour two seconds away.
    for i in range(120):
        rec.heard(
            "e9ca", 10.001 + i * 0.001,
            decoded={"subtype": "sensor_data", "counter": 50 + i, "source": "EX-CTR-B"},
            parties=other_party,
        )  # fmt: skip
    rec.heard(
        "e9ca", 12,
        decoded={"subtype": "sensor_data", "counter": 2, "source": "EX-CTR-A"},
        parties=party,
    )  # fmt: skip
    load(world, rec)
    client = world.browser()
    keys = _keys(world, "EX-Seq-Crowded", "e9ca")
    assert len(keys) == 122
    current, neighbour = keys[0], keys[-1]
    found = _item(client, current[0], current[1])["sequence"]
    assert found["field"] == "counter"
    assert [entry["key"] for entry in found["entries"]] == [current[0], neighbour[0]]
    assert [entry["position"] for entry in found["entries"]] == [1, 2]
    assert found["truncated"] is False


def test_device_sequence_scopes_candidates_before_paging(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    rec = data.Recording("sequence-bounded", "EX-Seq-Bounded", data.EMPTY_HOUR, data.SENSOR)
    party = [{"scheme": "bidcos", "value": "EX-CTR-A", "role": "device"}]
    other_party = [{"scheme": "bidcos", "value": "EX-CTR-B", "role": "device"}]
    rec.heard(
        "e9ca", 10,
        decoded={"subtype": "sensor_data", "counter": 1, "source": "EX-CTR-A"},
        parties=party,
    )  # fmt: skip
    # More than two pages of nearer frames from another device must be scoped out in SQL,
    # so the sequence query never pages through them with OFFSET.
    for i in range(210):
        rec.heard(
            "e9ca", 10.001 + i * 0.001,
            decoded={"subtype": "sensor_data", "counter": 50 + i, "source": "EX-CTR-B"},
            parties=other_party,
        )  # fmt: skip
    rec.heard(
        "e9ca", 12,
        decoded={"subtype": "sensor_data", "counter": 2, "source": "EX-CTR-A"},
        parties=party,
    )  # fmt: skip
    load(world, rec)
    client = world.browser()
    keys = _keys(world, "EX-Seq-Bounded", "e9ca")
    assert len(keys) == 212
    current, neighbour = keys[0], keys[-1]
    statements: list[str] = []
    execute = AsyncCursor.execute

    async def count(self: Any, query: Any, *args: Any, **kwargs: Any) -> Any:
        statements.append(str(query))
        return await execute(self, query, *args, **kwargs)

    monkeypatch.setattr(AsyncCursor, "execute", count)
    statements.clear()
    found = _item(client, current[0], current[1])["sequence"]
    assert found is not None
    assert [entry["key"] for entry in found["entries"]] == [current[0], neighbour[0]]
    assert [entry["position"] for entry in found["entries"]] == [1, 2]
    assert found["truncated"] is False
    event_queries = [
        sql
        for sql in statements
        if "FROM event e JOIN recording r" in sql and "ORDER BY abs(extract" in sql
    ]
    assert len(event_queries) == 1
