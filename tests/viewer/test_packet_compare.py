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


def test_inmarsat_sequence_uses_zero_based_packet_counts(world: World) -> None:
    parties = [
        {"scheme": "inmarsat-mes", "value": "EX-MES1", "role": "receiver"},
        {"scheme": "inmarsat-les", "value": "1:4", "role": "sender"},
    ]

    # Complete 3-packet message heard by two receivers: packets 0..2 end at index 2.
    first_rx = data.Recording("inm-complete-a", "EX-Inm-A", data.EMPTY_HOUR, data.SENSOR)
    second_rx = data.Recording("inm-complete-b", "EX-Inm-B", data.EMPTY_HOUR, data.SENSOR)
    for rec, second in ((first_rx, 10), (second_rx, 10.5)):
        rec.heard(
            "inmarsat-c",
            second,
            decoded={
                "variant": "message",
                "message_reference_number": 42,
                "number_of_packets": 3,
                "last_count": 64,
                "packet_numbers": [0, 1, 2],
                "packet_number": 2,
                "packet_sequence_number": 2,
                "sequence": 2,
            },
            parties=parties,
        )
    # Single-packet complete message (index 0 of 1) and unspecified count with non-zero last_count
    # (octet length in last packet, not a packet total).
    for rec, second in ((first_rx, 20), (second_rx, 20.5)):
        rec.heard(
            "inmarsat-c",
            second,
            decoded={
                "variant": "message",
                "message_reference_number": 43,
                "number_of_packets": 1,
                "last_count": 32,
                "packet_numbers": [0],
                "packet_number": 0,
                "packet_sequence_number": 0,
                "sequence": 0,
            },
            parties=parties,
        )
        rec.heard(
            "inmarsat-c",
            second + 10,
            decoded={
                "variant": "message",
                "message_reference_number": 44,
                "number_of_packets": 0,
                "last_count": 64,
                "packet_numbers": [0],
                "packet_number": 0,
                "packet_sequence_number": 0,
                "sequence": 0,
            },
            parties=parties,
        )
    load(world, first_rx)
    load(world, second_rx)
    client = world.browser()
    a_keys = _keys(world, "EX-Inm-A", "inmarsat-c")
    assert len(a_keys) == 3

    complete = _item(client, a_keys[0][0], a_keys[0][1])["sequence"]
    assert complete is not None
    assert complete["field"] == "message_reference_number"
    assert [entry["position"] for entry in complete["entries"]] == [2, 2]
    assert complete["gaps"] == []

    single = _item(client, a_keys[1][0], a_keys[1][1])["sequence"]
    assert single is not None
    assert [entry["position"] for entry in single["entries"]] == [0, 0]
    assert single["gaps"] == []

    unspecified = _item(client, a_keys[2][0], a_keys[2][1])["sequence"]
    assert unspecified is not None
    assert [entry["position"] for entry in unspecified["entries"]] == [0, 0]
    assert unspecified["gaps"] == []

    # Incomplete 3-packet messages still flag genuine interior and trailing zero-based gaps.
    incomplete = data.Recording(
        "inm-incomplete", "EX-Inm-Inc", data.EMPTY_HOUR + timedelta(minutes=10), data.SENSOR
    )
    for second, pos in ((1, 0), (2, 2)):
        incomplete.heard(
            "inmarsat-c",
            second,
            decoded={
                "variant": "message",
                "message_reference_number": 51,
                "number_of_packets": 3,
                "packet_sequence_number": pos,
            },
            parties=parties,
        )
    for second in (10, 11):
        incomplete.heard(
            "inmarsat-c",
            second,
            decoded={
                "variant": "message",
                "message_reference_number": 52,
                "number_of_packets": 3,
                "packet_sequence_number": 0,
            },
            parties=parties,
        )
    for second, pos in ((20, 0), (21, 1)):
        incomplete.heard(
            "inmarsat-c",
            second,
            decoded={
                "variant": "message",
                "message_reference_number": 53,
                "number_of_packets": 3,
                "packet_sequence_number": pos,
            },
            parties=parties,
        )
    load(world, incomplete)
    inc_keys = _keys(world, "EX-Inm-Inc", "inmarsat-c")
    assert len(inc_keys) == 6

    middle_gap = _item(client, inc_keys[0][0], inc_keys[0][1])["sequence"]
    assert middle_gap is not None
    assert [entry["position"] for entry in middle_gap["entries"]] == [0, 2]
    assert middle_gap["gaps"] == [{"after": 0, "before": 2, "missing": [1]}]

    two_trailing = _item(client, inc_keys[2][0], inc_keys[2][1])["sequence"]
    assert two_trailing is not None
    assert [entry["position"] for entry in two_trailing["entries"]] == [0, 0]
    assert two_trailing["gaps"] == [{"after": 0, "before": None, "missing": [1, 2]}]

    one_trailing = _item(client, inc_keys[4][0], inc_keys[4][1])["sequence"]
    assert one_trailing is not None
    assert [entry["position"] for entry in one_trailing["entries"]] == [0, 1]
    assert one_trailing["gaps"] == [{"after": 1, "before": None, "missing": [2]}]


def test_sequence_totals_distinguish_counts_from_final_indices(world: World) -> None:
    rec = data.Recording("seq-bounds", "EX-Seq-Bounds", data.EMPTY_HOUR, data.SENSOR)
    party = [{"scheme": "example", "value": "EX-DEV1", "role": "device"}]
    # 1-based count: parts 1 and 2 of 3 still miss part 3.
    for second, part in ((1, 1), (2, 2)):
        rec.heard(
            "x3d",
            second,
            decoded={"type": "Standard", "msg_id": 101, "part": part, "parts": 3},
            parties=party,
        )
    # 1-based complete count: parts 1, 2, 3 of 3 have no gaps.
    for second, part in ((10, 1), (11, 2), (12, 3)):
        rec.heard(
            "x3d",
            second,
            decoded={"type": "Standard", "msg_id": 102, "part": part, "parts": 3},
            parties=party,
        )
    # Observed 0-based count: segments 0 and 1 of 3 miss only 2, not 3.
    for second, segment in ((20, 0), (21, 1)):
        rec.heard(
            "x3d",
            second,
            decoded={"type": "Standard", "msg_id": 103, "segment": segment, "blocks": 3},
            parties=party,
        )
    # Explicit final index (not a count): ORBCOMM 0-based part 0, 1 with last=2 misses [2],
    # and complete 0, 1, 2 with last=2 has no gap; boolean last flag is ignored.
    for second, part, last in ((30, 0, 2), (31, 1, 2)):
        rec.heard(
            "orbcomm",
            second,
            decoded={"variant": "message", "message_id": 201, "part": part, "last": last},
        )
    for second, part in ((40, 0), (41, 1), (42, 2)):
        rec.heard(
            "orbcomm",
            second,
            decoded={"variant": "message", "message_id": 202, "part": part, "last": 2},
        )
    for second, part, last in ((50, 0, False), (51, 1, True)):
        rec.heard(
            "orbcomm",
            second,
            decoded={"variant": "message", "message_id": 203, "part": part, "last": last},
        )
    load(world, rec)
    client = world.browser()

    x3d_keys = _keys(world, "EX-Seq-Bounds", "x3d")
    assert len(x3d_keys) == 7
    assert _item(client, x3d_keys[0][0], x3d_keys[0][1])["sequence"]["gaps"] == [
        {"after": 2, "before": None, "missing": [3]}
    ]
    assert _item(client, x3d_keys[2][0], x3d_keys[2][1])["sequence"]["gaps"] == []
    assert _item(client, x3d_keys[5][0], x3d_keys[5][1])["sequence"]["gaps"] == [
        {"after": 1, "before": None, "missing": [2]}
    ]

    orb_keys = _keys(world, "EX-Seq-Bounds", "orbcomm")
    assert len(orb_keys) == 7
    assert _item(client, orb_keys[0][0], orb_keys[0][1])["sequence"]["gaps"] == [
        {"after": 1, "before": None, "missing": [2]}
    ]
    assert _item(client, orb_keys[2][0], orb_keys[2][1])["sequence"]["gaps"] == []
    assert _item(client, orb_keys[5][0], orb_keys[5][1])["sequence"]["gaps"] == []


def test_numbered_messages_flag_missing_initial_parts_without_breaking_hops_or_assembled_rows(
    world: World,
) -> None:
    rec = data.Recording("seq-leading", "EX-Seq-Lead", data.EMPTY_HOUR, data.SENSOR)
    # Zero-based ORBCOMM message missing initial part 0 (only parts 1 and 2 observed).
    for second, part, last in ((1, 1, False), (2, 2, True)):
        rec.heard(
            "orbcomm",
            second,
            decoded={"variant": "message", "message_id": 77, "part": part, "last": last},
        )
    # One-based numbered message missing initial part 1 (parts 2 and 3 of 3), and another missing
    # both initial part 1 and trailing part 4 (parts 2 and 3 of 4).
    dev_party = [{"scheme": "example", "value": "EX-LEAD", "role": "device"}]
    for second, part in ((10, 2), (11, 3)):
        rec.heard(
            "x3d",
            second,
            decoded={"type": "Standard", "msg_id": 301, "part": part, "parts": 3},
            parties=dev_party,
        )
    for second, part in ((20, 2), (21, 3)):
        rec.heard(
            "x3d",
            second,
            decoded={"type": "Standard", "msg_id": 302, "part": part, "parts": 4},
            parties=dev_party,
        )
    # Hop observations starting at hop 2 must not report a missing hop 1.
    mesh_party = [{"scheme": "meshtastic", "value": "EX-HOP-SRC", "role": "sender"}]
    for second, hop_limit in ((30, 3), (31, 2)):
        rec.heard(
            "meshtastic",
            second,
            decoded={
                "type": "PHY frame",
                "source": "EX-HOP-SRC",
                "packet_id": 88,
                "hop_start": 4,
                "hop_limit": hop_limit,
            },
            parties=mesh_party,
        )
    # Assembled Inmarsat-C rows:
    # 1) Missing packet 0 in packet_numbers ([1, 2]) flags leading [0].
    # 2) Complete row without packet_numbers (only final packet_sequence_number=2 of 3) stays empty.
    # 3) Incomplete [0] alongside complete [0, 1, 2] stays empty (no bogus interior gap).
    inm_parties = [
        {"scheme": "inmarsat-mes", "value": "EX-MES2", "role": "receiver"},
        {"scheme": "inmarsat-les", "value": "1:5", "role": "sender"},
    ]
    for second in (40, 41):
        rec.heard(
            "inmarsat-c",
            second,
            decoded={
                "variant": "message",
                "message_reference_number": 91,
                "number_of_packets": 3,
                "packet_numbers": [1, 2],
                "packet_sequence_number": 2,
                "incomplete": True,
            },
            parties=inm_parties,
        )
    for second in (50, 51):
        rec.heard(
            "inmarsat-c",
            second,
            decoded={
                "variant": "message",
                "message_reference_number": 92,
                "number_of_packets": 3,
                "packet_sequence_number": 2,
            },
            parties=inm_parties,
        )
    for second, numbers, pos in ((60, [0], 0), (61, [0, 1, 2], 2)):
        rec.heard(
            "inmarsat-c",
            second,
            decoded={
                "variant": "message",
                "message_reference_number": 93,
                "number_of_packets": 3,
                "packet_numbers": numbers,
                "packet_sequence_number": pos,
            },
            parties=inm_parties,
        )
    load(world, rec)
    client = world.browser()

    orb_keys = _keys(world, "EX-Seq-Lead", "orbcomm")
    assert _item(client, orb_keys[0][0], orb_keys[0][1])["sequence"]["gaps"] == [
        {"after": None, "before": 1, "missing": [0]}
    ]

    x3d_keys = _keys(world, "EX-Seq-Lead", "x3d")
    assert _item(client, x3d_keys[0][0], x3d_keys[0][1])["sequence"]["gaps"] == [
        {"after": None, "before": 2, "missing": [1]}
    ]
    assert _item(client, x3d_keys[2][0], x3d_keys[2][1])["sequence"]["gaps"] == [
        {"after": None, "before": 2, "missing": [1]},
        {"after": 3, "before": None, "missing": [4]},
    ]

    mesh_keys = _keys(world, "EX-Seq-Lead", "meshtastic")
    mesh_seq = _item(client, mesh_keys[0][0], mesh_keys[0][1])["sequence"]
    assert [entry["position"] for entry in mesh_seq["entries"]] == [2, 3]
    assert mesh_seq["gaps"] == []

    inm_keys = _keys(world, "EX-Seq-Lead", "inmarsat-c")
    assert _item(client, inm_keys[0][0], inm_keys[0][1])["sequence"]["gaps"] == [
        {"after": None, "before": 1, "missing": [0]}
    ]
    assert _item(client, inm_keys[2][0], inm_keys[2][1])["sequence"]["gaps"] == []
    assert _item(client, inm_keys[4][0], inm_keys[4][1])["sequence"]["gaps"] == []
