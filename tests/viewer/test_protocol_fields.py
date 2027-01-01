"""Protocol fields at the search API, with invented data through the real importer."""

from pathlib import Path

from starlette.testclient import TestClient

from airsweeper.packet_protocols import PROTOCOLS
from airsweeper.viewer import create_app
from tests.viewer.data import CLOCK_CHANGE, TRUNKED, Recording
from tests.viewer.test_app import settings
from tests.viewer.test_edits import World, world
from tests.viewer.test_refresh import catch_up, load

pytest_plugins = ["tests.test_listen_search"]
__all__ = ["world"]


def test_protocol_fields_discovery(tmp_path: Path) -> None:
    with TestClient(create_app(settings(tmp_path)), "http://localhost") as client:
        response = client.get("/api/v1/search/fields")
    assert response.status_code == 200
    reply = response.json()
    exact = set(reply["exact"])
    # Compare independent reader declarations with the public API, not with its own source.
    for protocol in PROTOCOLS:
        if protocol.named_fields:
            assert set(protocol.named_fields) <= set(reply["types"][protocol.mode]) & exact

    expected = {
        "ads-b": "icao",
        "mode-s": "squawk",
        "acars": "flight_id",
        "vdl2": "control",
        "uat": "icao",
        "dme": "facts.spacing",
        "nav-ident": "variant",
        "ais": "mmsi",
        "dsc-vhf": "category",
        "dsc-mf": "category",
        "navtex": "carries",
        "rs41": "telemetry.id",
        "dfm": "telemetry.id",
        "m10": "telemetry.id",
        "m20": "telemetry.id",
        "beacon-406": "serial",
        "orbcomm": "variant",
        "inmarsat-c": "station",
        "iridium": "beam_id",
        "lrpt": "satellite",
        "hrpt": "satellite",
        "p25": "nac",
        "dstar": "repeater",
        "m17": "can",
        "dpmr": "communications_mode",
        "edacs": "channel",
        "smartnet": "command",
        "lj1200": "address",
        "wmbus": "manufacturer",
        "wize-ld1200": "length",
        "knx-rf": "serial_or_domain",
        "enocean": "rorg",
        "zwave": "home",
        "sigfox": "device",
        "lorawan": "device_address",
        "meshtastic": "packet_id",
        "meshcore": "profile_hint",
        "fx25": "source",
        "lte": "plmn",
        "nr": "pci",
        "gsm": "cell_id",
        "dab": "ensemble_label",
        "dvb-t": "code_rate",
        "rds": "pi",
    }
    missing = {
        kind: name for kind, name in expected.items() if name not in reply["types"].get(kind, ())
    }
    assert not missing, "Public protocol fields are absent from search discovery"
    assert {"flight", "icao", "mmsi", "plmn", "cell_id", "pi", "ps", "serial"} <= exact
    assert {"frame_hex", "meta_hex", "payload_hex", "radiotext"}.isdisjoint(exact)


def test_aviation_fields_discovery(tmp_path: Path) -> None:
    with TestClient(create_app(settings(tmp_path)), "http://localhost") as client:
        response = client.get("/api/v1/search/fields")
    assert response.status_code == 200
    reply = response.json()
    exact = set(reply["exact"])
    expected = {
        "mode-s": {"bds", "fs", "wind_speed_kt", "temperature_c", "mach", "qnh_hpa"},
        "ads-b": {"emitter_category", "surface_angle_deg", "tcas_ara", "autopilot", "adsb_version"},
        "uat": {
            "callsign",
            "squawk",
            "emergency_status",
            "north_velocity_kt",
            "course_deg",
            "nac_p",
            "ground_station_latitude",
            "ground_station_longitude",
        },
    }
    missing = {
        mode: sorted(names - (set(reply["types"][mode]) & exact))
        for mode, names in expected.items()
        if not names <= set(reply["types"][mode]) & exact
    }
    assert not missing, "Aviation metadata is missing from search discovery"
    assert {"frame_hex", "payload_hex", "cpr_lat", "cpr_lon", "products"}.isdisjoint(exact)


def _search(client: TestClient, query: str) -> list[tuple[str, str]]:
    response = client.get("/api/v1/search", params={"q": query})
    assert response.status_code == 200, response.text
    return [(item["type"], item["kind"]) for item in response.json()["items"]]


def test_protocol_fields_exact_search(world: World) -> None:
    made = Recording("field-filters", "EX-Radio", CLOCK_CHANGE, TRUNKED)
    made.heard("ads-b", 1, decoded={"icao": "EX-ICAO", "callsign": "EX-Flier"})
    made.heard("acars", 2, decoded={"flight_id": "EX-Flight"})
    made.heard("ais", 3, decoded={"mmsi": "EX-MMSI"})
    made.heard("lte", 4, decoded={"plmn": "EX-PLMN", "cell_id": 17})
    made.heard("rs41", 5, decoded={"telemetry": {"id": "EX-Sonde"}})
    made.add("observations", "rds", 6, pi="DEMO", station="EX Service", pty=1)
    load(world, made)
    catch_up(world)
    client = world.browser()

    assert _search(client, "kind:frame icao:EX-ICAO") == [("ads-b", "frame")]
    assert _search(client, "kind:frame flight:EX-Flight") == [("acars", "frame")]
    assert _search(client, "kind:frame mmsi:EX-MMSI") == [("ais", "frame")]
    assert _search(client, "kind:frame plmn:EX-PLMN cell_id:17") == [("lte", "frame")]
    assert _search(client, "kind:frame serial:EX-Sonde") == [("rs41", "frame")]
    assert _search(client, 'pi:DEMO ps:"EX Service" pty:1') == [("rds", "signal")]
    assert _search(client, "kind:frame plmn:EX-PLMN cell_id:18") == []


def test_clear_broadcast_fields_reach_packet_search(world: World) -> None:
    from airsweeper.listen_devices import packets
    from tests.test_clear_payload_readers import clear_broadcast_iq

    made = Recording("clear-field-filters", "EX-Radio", CLOCK_CHANGE, TRUNKED)
    queries = {
        "ble-adv": "pdu_type:ADV_NONCONN_IND",
        "ieee802154": "mac.source_pan:abcd",
        "dect": "physical_mac_capabilities:16384",
        "ermes": "country_code:99",
    }
    for slot, mode in enumerate(queries, start=1):
        iq, rate, hz, _, _ = clear_broadcast_iq(mode)
        for offset, _, fields, *_ in packets(iq, rate, mode, hz=hz):
            made.heard(mode, slot + offset, decoded=fields)
    load(world, made)
    catch_up(world)
    client = world.browser()
    for mode, query in queries.items():
        assert _search(client, f"kind:frame {query}") == [(mode, "frame")]
        response = client.get("/api/v1/packets", params={"type": mode, "check": "passed"})
        assert response.status_code == 200
        assert {row["type"] for row in response.json()["items"]} == {mode}
    assert _search(client, "kind:frame country_code:98") == []


def test_aviation_fields_exact_search(world: World) -> None:
    made = Recording("aviation-filters", "EX-Radio", CLOCK_CHANGE, TRUNKED)
    intention = {"bds": "4,0", "mcp_altitude_ft": 7360, "qnh_hpa": 1009.7}
    made.heard("mode-s", 1, decoded=intention)
    made.heard("mode-s", 2, decoded={**intention, "protected": True})
    made.heard("ads-b", 3, decoded={"type_code": 29, "autopilot": True, "qnh_hpa": 1009.6})
    made.heard("ads-b", 4, decoded={"type_code": 29, "autopilot": False, "qnh_hpa": 1009.6})
    made.add(
        "positions",
        "uat",
        5,
        passed=True,
        check="example",
        latitude=0.0625,
        longitude=-0.0625,
        decoded={"speed_kmh": 92.6, "course_deg": 90, "nac_p": 9},
    )
    made.heard(
        "uat",
        6,
        decoded={
            "variant": "ground",
            "slot_id": 7,
            "ground_station_latitude": -0.125,
            "ground_station_longitude": 0.125,
        },
    )
    load(world, made)
    catch_up(world)
    client = world.browser()

    assert _search(client, 'kind:frame bds:"4,0" qnh_hpa:1009.7') == [("mode-s", "frame")]
    assert _search(client, "kind:frame autopilot:true qnh_hpa:1009.6") == [("ads-b", "frame")]
    assert _search(client, "kind:frame autopilot:true qnh_hpa:1009.7") == []
    assert _search(client, "kind:frame has:position speed_kmh:92.6 course_deg:90") == [
        ("uat", "frame")
    ]
    assert _search(client, "kind:frame ground_station_latitude:-0.125 slot_id:7") == [
        ("uat", "frame")
    ]


def test_protocol_fields_dotted_keys(world: World) -> None:
    made = Recording("dotted-fields", "EX-Radio", CLOCK_CHANGE, TRUNKED)
    made.heard("zigbee-subghz", 1, decoded={"mac.source": "EX-Flat"})
    made.heard("zigbee-subghz", 2, decoded={"mac": {"source": "EX-Nested"}})
    made.heard("zigbee-subghz", 3, decoded={"mac.destination": "EX-Flat", "other.dot": "EX-Flat"})
    made.heard("beacon-homing", 4, protected=True, **{"facts.symbol_rate": 1725})
    made.heard("beacon-homing", 5, protected=True, facts={"symbol_rate": 1726})
    load(world, made)
    catch_up(world)
    client = world.browser()

    assert _search(client, "kind:frame mac.source:EX-Flat") == [("zigbee-subghz", "frame")], (
        "Advertised literal dotted field not searchable"
    )
    assert _search(client, "kind:frame field.mac.source:EX-Nested") == [("zigbee-subghz", "frame")]
    assert _search(client, "kind:frame field.other.dot:EX-Flat") == []
    assert _search(client, "kind:frame facts.symbol_rate:1725") == []
    assert _search(client, "kind:frame facts.symbol_rate:1726") == [("beacon-homing", "frame")]


def test_protocol_fields_label_search(world: World) -> None:
    made = Recording("frame-labels", "EX-Radio", CLOCK_CHANGE, TRUNKED)
    made.heard("ads-b", 1, decoded={"callsign": "Inventedflier"})
    made.heard("acars", 2, decoded={"flight_id": "Inventedflight", "registration": "Inventedtail"})
    made.heard("ais", 3, decoded={"vessel_name": "Inventedvessel"})
    made.heard("lrpt", 4, decoded={"satellite": "Inventedplanet"})
    made.heard("dab", 5, decoded={"ensemble_label": "Inventedensemble"})
    made.heard("rds", 6, decoded={"station": "Inventedstation"})
    made.heard("ads-b", 7, decoded={"icao": "EX-ICAO", "type_code": 11})
    made.heard("p25", 8, decoded={"station": "Inventedcontrol", "nac": 3})
    made.heard("dab", 9, False, decoded={"ensemble_label": "Inventedunchecked"})
    made.heard("acars", 10, decoded={"protected": True, "registration": "Inventedwithheld"})
    made.add(
        "messages",
        "ais",
        11,
        passed=None,
        decoded={"vessel_name": "Inventedpartial"},
        partial_decode={"reason": "truncated"},
    )
    load(world, made)
    catch_up(world)
    client = world.browser()

    for kind, label in (
        ("ads-b", "Inventedflier"),
        ("acars", "Inventedflight"),
        ("acars", "Inventedtail"),
        ("ais", "Inventedvessel"),
        ("lrpt", "Inventedplanet"),
        ("dab", "Inventedensemble"),
        ("rds", "Inventedstation"),
    ):
        assert _search(client, label) == [(kind, "frame")], "Checked frame label not searchable"
        assert _search(client, f"place:{label}") == [(kind, "frame")]
    for label in ("Inventedcontrol", "Inventedunchecked", "Inventedwithheld", "Inventedpartial"):
        assert _search(client, f"kind:frame place:{label}") == []
    assert world.pg.execute(
        "SELECT protocol FROM viewer_derived.search_item ORDER BY t"
    ).fetchall() == [
        ("ads-b",),
        ("acars",),
        ("ais",),
        ("lrpt",),
        ("dab",),
        ("rds",),
    ]
