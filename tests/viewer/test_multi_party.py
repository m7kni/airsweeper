"""Multi-party attribution and telemetry replay through real stores and APIs."""

from datetime import UTC, datetime, timedelta

from airsweeper import listen_meters, telemetry_replay
from airsweeper.synth.srd import mbus_format_b
from airsweeper.viewer import position_backfill
from tests.viewer import data
from tests.viewer.test_edits import World, world
from tests.viewer.test_refresh import load

pytest_plugins = ["tests.test_listen_search"]
__all__ = ["world"]

START = datetime(2025, 4, 2, tzinfo=UTC)
DMR = {"scheme": "dmr-radio", "role": "sender", "value": "EX-Multi-Radio"}
IP = {"scheme": "ip", "role": "sender", "value": "192.0.2.24"}
SCHEMES = (
    "icao24",
    "dmr-radio",
    "tetra-ssi",
    "p25-radio",
    "nxdn-radio",
    "dpmr-radio",
    "callsign",
    "registration",
    "ysf-radio",
    "mmsi",
    "sonde",
    "meshtastic",
    "meshcore",
    "beacon-406",
    "inmarsat-mes",
)


def _recording(name: str) -> data.Recording:
    return data.Recording(name, "EX-Receiver", START, data.TRUNKED)


def _position(recording: data.Recording, second: int, form: str, parties: list[dict]) -> None:
    recording.add(
        "positions",
        "example",
        second,
        passed=True,
        check="example",
        latitude=0,
        longitude=0,
        format=form,
        parties=parties,
    )


def _ramses_frame() -> bytes:
    frame = bytes.fromhex("34 000002 0008 02 0264")
    return frame + bytes([-sum(frame) % 256])


def _wize_frame() -> bytes:
    # Synthetic clear Wize DATA: TST, address 04030201, version 1, water.
    header = bytes.fromhex("44 7452 01020304 0107 20 30 07 0102 05")
    footer = bytes.fromhex("11223344 012c aabb")
    payload = (header + bytes(range(1, 29)) + footer).ljust(51, b"\0")
    frame = bytes([len(payload)]) + payload
    crc = 0
    for byte in frame:
        crc ^= byte
        for _ in range(8):
            crc = (crc << 1 ^ (0x87 if crc & 0x80 else 0)) & 255
    return frame + bytes([crc ^ 0xFF])


def _replay(world: World, recording: data.Recording, protocol: str) -> dict:
    load(world, recording)
    recording_id = world.pg.execute("SELECT id FROM radio.recording").fetchone()[0]
    return telemetry_replay.replay(
        world.pg,
        protocol=protocol,
        recording_id=recording_id,
        start=START,
        stop=START + timedelta(seconds=10),
        limit=10,
        apply=True,
    )


def test_loader_ranks_dmr_measurements_and_keeps_both_ysf_identities(world: World) -> None:
    recording = _recording("multi-party-dmr-ysf")
    reading = {"name": "battery_charge", "value": 80, "unit": "%"}
    recording.heard("dmr-data", 1, parties=[DMR, IP], measurements=[reading])
    recording.add(
        "positions",
        "ysf",
        2,
        passed=True,
        check="example",
        latitude=0,
        longitude=0,
        decoded={"source": "EX-FUSION", "source_id": "EX-YSF"},
        measurements=[{"name": "speed", "value": 2, "unit": "kn"}],
    )
    load(world, recording)

    assert world.pg.execute(
        """SELECT p.value FROM radio.measurement m JOIN radio.party p ON p.id=m.party_id
        WHERE m.name='battery_charge'"""
    ).fetchall() == [(DMR["value"],)], "DMR UDP measurement lost its radio owner"
    assert world.pg.execute(
        """SELECT p.scheme,p.value FROM radio.event e
        JOIN radio.protocol proto ON proto.id=e.protocol_id
        JOIN radio.event_party ep ON ep.event_id=e.id JOIN radio.party p ON p.id=ep.party_id
        WHERE proto.name='ysf' ORDER BY p.scheme"""
    ).fetchall() == [("callsign", "EX-FUSION"), ("ysf-radio", "EX-YSF")]
    assert world.pg.execute(
        """SELECT p.scheme,p.value FROM radio.position o
        JOIN radio.party p ON p.id=o.party_id"""
    ).fetchall() == [("callsign", "EX-FUSION")]
    assert world.pg.execute(
        """SELECT p.scheme,p.value FROM radio.measurement m
        JOIN radio.party p ON p.id=m.party_id WHERE m.name='speed'"""
    ).fetchall() == [("callsign", "EX-FUSION")]


def test_loader_ranks_every_station_scheme_and_preserves_ambiguity(world: World) -> None:
    recording = _recording("multi-party-schemes")
    for index, scheme in enumerate(SCHEMES, 1):
        station = {"scheme": scheme, "role": "sender", "value": f"EX-Owner-{index}"}
        parties = [IP, station]
        if scheme == "icao24":
            parties.append({"scheme": "registration", "role": "sender", "value": "EX-Registration"})
        _position(recording, index, f"ex-{scheme}", parties)
    _position(
        recording,
        len(SCHEMES) + 1,
        "ex-ambiguous",
        [IP, DMR, {**DMR, "value": "EX-Other-Radio"}],
    )
    load(world, recording)

    rows = world.pg.execute(
        """SELECT o.format,p.scheme,p.value FROM radio.position o
        LEFT JOIN radio.party p ON p.id=o.party_id ORDER BY o.t"""
    ).fetchall()
    expected = [
        (f"ex-{scheme}", scheme, f"EX-Owner-{index}") for index, scheme in enumerate(SCHEMES, 1)
    ]
    assert rows == [*expected, ("ex-ambiguous", None, None)]


def test_backfill_repairs_every_dmr_position_format_and_measurement(world: World) -> None:
    recording = _recording("multi-party-backfill")
    formats = ("dmr-lrrp", "dmr-hytera", "dmr-locn", "dmr-lip", "dmr-gps", "dmr-udt")
    for index, form in enumerate(formats, 1):
        recording.add(
            "positions",
            form,
            index,
            passed=True,
            check="example",
            latitude=0,
            longitude=0,
            parties=[DMR, IP],
        )
    recording.heard(
        "dmr-data",
        20,
        parties=[DMR, IP],
        measurements=[{"name": "battery_charge", "value": 80, "unit": "%"}],
    )
    load(world, recording)
    world.pg.execute("UPDATE radio.position SET party_id=NULL")
    world.pg.execute("UPDATE radio.measurement SET party_id=NULL")
    first, stop = world.pg.execute("SELECT min(id),max(id)+1 FROM radio.event").fetchone()

    repaired = position_backfill.repair(world.pg, first, stop, apply=True)

    assert world.pg.execute(
        """SELECT o.format,p.value FROM radio.position o
        LEFT JOIN radio.party p ON p.id=o.party_id ORDER BY o.t"""
    ).fetchall() == [(form, DMR["value"]) for form in formats]
    assert world.pg.execute(
        """SELECT p.value FROM radio.measurement m
        LEFT JOIN radio.party p ON p.id=m.party_id"""
    ).fetchall() == [(DMR["value"],)]
    assert repaired == len(formats) + 1


def test_positions_api_projects_dmr_application_and_action(world: World) -> None:
    recording = _recording("multi-party-api")
    recording.add(
        "positions",
        "dmr-locn",
        1,
        passed=True,
        check="example",
        latitude=0,
        longitude=0,
        decoded={"mnis_application": 7, "action": "invented location report"},
        parties=[DMR],
    )
    load(world, recording)

    reply = world.browser().get("/api/v1/positions", params={"q": "type:dmr-locn"})
    assert reply.status_code == 200, reply.text
    [point] = reply.json()["points"]
    assert point["mnis_application"] == 7
    assert point["action"] == "invented location report"


def test_replay_assigns_ramses_measurement_to_address_zero(world: World) -> None:
    recording = _recording("multi-party-ramses")
    first = {"scheme": "ramses2", "value": "13a579", "role": "address-0"}
    other = {"scheme": "ramses2", "value": "27c568", "role": "address-1"}
    recording.heard(
        "ramses2", 1, decoded={"frame_hex": _ramses_frame().hex()}, parties=[first, other]
    )

    assert _replay(world, recording, "ramses2") == {
        "selected_frames": 1,
        "changed_frames": 1,
        "new_measurements": 1,
    }
    assert world.pg.execute(
        """SELECT p.value,m.value,m.unit FROM radio.measurement m
        LEFT JOIN radio.party p ON p.id=m.party_id"""
    ).fetchall() == [("13a579", 50, "%")]


def test_replay_consumes_verified_default_key_meter_facts(world: World) -> None:
    raw = bytes(
        mbus_format_b(
            list(bytes.fromhex("44 7452 00000001 01 07 7b 01 00 00 05 3412 7856 02130300"))
        )
    )
    parsed = listen_meters.parse_frame(raw)
    assert parsed and parsed["security_mode"] == 5
    recording = _recording("multi-party-default-key-meter")
    device = {"scheme": "wmbus", "value": "EX-Default-Meter", "role": "device"}
    # This is the verified stored result of the published/default-key decoder.
    # The older raw parser still sees only the secured envelope.
    recording.heard(
        "wmbus",
        1,
        decoded={
            "frame_hex": raw.hex(),
            "security_mode": 5,
            "key_source": "default",
            "protection": "obfuscated",
            "protected": True,
            "complete": True,
            "payload_checked": True,
            "certainty": "decoded",
            "manufacturer_code": "TST",
            "medium_name": "water",
            "measurements": [{"name": "volume_1", "value": 0.003, "unit": "m³"}],
        },
        parties=[device],
    )
    load(world, recording)
    # Simulate an old search copy whose typed reading was not loaded.
    world.pg.execute("DELETE FROM radio.measurement")
    recording_id = world.pg.execute("SELECT id FROM radio.recording").fetchone()[0]

    assert telemetry_replay.replay(
        world.pg,
        protocol="wmbus",
        recording_id=recording_id,
        start=START,
        stop=START + timedelta(seconds=10),
        limit=10,
        apply=True,
    ) == {"selected_frames": 1, "changed_frames": 1, "new_measurements": 1}
    assert world.pg.execute(
        """SELECT p.value,m.value,m.unit FROM radio.measurement m
        JOIN radio.party p ON p.id=m.party_id"""
    ).fetchall() == [("EX-Default-Meter", 0.003, "m³")]
    facts = world.pg.execute("SELECT fields->'clear_telemetry_replay' FROM radio.event").fetchone()[
        0
    ]
    assert facts["key_source"] == "default" and facts["security_mode"] == 5
    assert facts["protection"] == "obfuscated"


def test_replay_ramses_address_zero_boundaries(world: World) -> None:
    recording = _recording("multi-party-ramses-boundaries")
    parties = (
        {"scheme": "ramses2", "value": "fffffe", "role": "address-0"},
        {"scheme": "example", "value": "13a579", "role": "address-0"},
        {"scheme": "ramses2", "value": "EX-Invalid", "role": "address-0"},
    )
    for second, party in enumerate(parties, 1):
        recording.heard(
            "ramses2", second, decoded={"frame_hex": _ramses_frame().hex()}, parties=[party]
        )

    assert _replay(world, recording, "ramses2") == {
        "selected_frames": 3,
        "changed_frames": 3,
        "new_measurements": 3,
    }
    assert world.pg.execute(
        """SELECT p.value FROM radio.measurement m
        LEFT JOIN radio.party p ON p.id=m.party_id ORDER BY m.t"""
    ).fetchall() == [(None,), (None,), (None,)]


def test_replay_repairs_existing_unowned_ramses_measurement(world: World) -> None:
    recording = _recording("multi-party-ramses-repair")
    parties = (
        {"scheme": "ramses2", "value": "13a579", "role": "address-0"},
        {"scheme": "ramses2", "value": "fffffe", "role": "address-0"},
        {"scheme": "example", "value": "13a579", "role": "address-0"},
        {"scheme": "ramses2", "value": "EX-Invalid", "role": "address-0"},
    )
    for second, party in enumerate(parties, 1):
        recording.heard(
            "ramses2",
            second,
            decoded={"frame_hex": _ramses_frame().hex()},
            parties=[party],
            measurements=[{"name": "relay_demand_pct", "value": 50, "unit": "%"}],
        )
    load(world, recording)
    # Existing replay readings have no owner and an older stored value.
    world.pg.execute("UPDATE radio.measurement SET party_id=NULL, value=99")
    recording_id = world.pg.execute("SELECT id FROM radio.recording").fetchone()[0]

    def replay() -> dict:
        return telemetry_replay.replay(
            world.pg,
            protocol="ramses2",
            recording_id=recording_id,
            start=START,
            stop=START + timedelta(seconds=10),
            limit=10,
            apply=True,
        )

    assert replay() == {
        "selected_frames": 4,
        "changed_frames": 4,
        "new_measurements": 1,
    }
    assert world.pg.execute(
        """SELECT p.value,m.value,m.unit FROM radio.measurement m
        LEFT JOIN radio.party p ON p.id=m.party_id ORDER BY m.t"""
    ).fetchall() == [
        ("13a579", 99, "%"),
        (None, 99, "%"),
        (None, 99, "%"),
        (None, 99, "%"),
    ]
    assert replay() == {"selected_frames": 4, "changed_frames": 0, "new_measurements": 0}


def test_replay_supports_wize_ld1200(world: World) -> None:
    recording = _recording("multi-party-wize")
    device = {"scheme": "wize", "value": "EX-Wize", "role": "device"}
    recording.heard("wize-ld1200", 1, decoded={"frame_hex": _wize_frame().hex()}, parties=[device])

    assert _replay(world, recording, "wize-ld1200") == {
        "selected_frames": 1,
        "changed_frames": 1,
        "new_measurements": 0,
    }
    facts = world.pg.execute("SELECT fields->'clear_telemetry_replay' FROM radio.event").fetchone()[
        0
    ]
    assert facts["manufacturer_code"] == "TST" and facts["medium_name"] == "water"
    assert not {"frame_hex", "body_hex", "l7_hex"} & facts.keys()
