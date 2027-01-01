"""Trunked protocol coverage and infrastructure observations on an invented replica."""

from tests.viewer import data
from tests.viewer.data import trunked
from tests.viewer.test_edits import World, world
from tests.viewer.test_refresh import catch_up
from tests.viewer.test_trunked import DATES, ask

pytest_plugins = ["tests.test_listen_search"]
__all__ = ["world"]


def test_trunked_protocol_coverage_and_grant_recipient(world: World) -> None:
    made = trunked.recording("ex-trunked-protocols")
    for at, mode in enumerate(("dmr-gps", "dmr-udt", "dmr-lip", "dmr-hytera", "dmr-locn")):
        made.add("positions", mode, at, passed=True, check="example", latitude=0, longitude=0)
    for at, mode in enumerate(("dpmr", "dpmr-data", "dpmr-radio"), 5):
        made.heard(mode, at, decoded={"type": "control"}, parties=[
            {"scheme": "dpmr-radio", "role": "source", "value": "EX-Radio"},
        ])  # fmt: skip
    for at, extra in ((8, {}), (9, {"grant": "voice-group", "channel": 7})):
        made.heard("smartnet", at, decoded={"type": "osw", **extra}, parties=[
            {"scheme": "smartnet-group", "role": "address", "value": "EX-Group"},
        ])  # fmt: skip
    trunked.install(world.pg, world.folder, made, replica=True)
    client = world.browser()
    for refreshed in (False, True):
        if refreshed:
            catch_up(world)
        dmr = ask(client, "summary", view="channels", system="DMR")["rows"]
        assert [row["events"] for row in dmr] == [5], (
            "DMR position protocols missing from trunked counts"
        )
        [dpmr] = ask(client, "summary", view="channels", system="dPMR")["rows"]
        assert dpmr["frames"] == 3
        [radio] = ask(client, "summary", view="handsets", system="dPMR")["rows"]
        assert radio["who"]["id"] == "dpmr-radio::EX-Radio"
        scope = {"system": "SmartNet", "recipient": "smartnet-group::EX-Group"}
        [grant] = ask(client, "items", **scope)["items"]
        assert grant["from"] == []
        assert [p["id"] for p in grant["to"]] == ["smartnet-group::EX-Group"]
        assert (grant["activity"], grant["grant_channel"], grant["possible_call"]) == (
            "grant",
            7,
            None,
        )
        assert ask(client, "summary", view="frames", **scope)["events"] == 1
        assert ask(client, "summary", view="pairs", system="SmartNet")["rows"] == []


def test_trunked_monthly_control_columns(world: World) -> None:
    made = trunked.recording("ex-trunked-control-columns")
    made.heard("dmr", 1, decoded={
        "type": "CSBK", "slot": "01", "colour": "02", "opcode": "003",
        "manufacturer": "004", "service": "example grant", "channel": 9,
    })  # fmt: skip
    made.heard("dmr", 2, decoded={"type": "CSBK", "slot": 1, "colour": 2, "opcode": 3})
    trunked.install(world.pg, world.folder, made, replica=True)
    client = world.browser()
    controls = {"slot": 1, "colour": 2, "opcode": 3, "activity": "grant"}
    for refreshed in (False, True):
        if refreshed:
            catch_up(world)
        rows = ask(client, "items", **DATES, **controls)["items"]
        assert len(rows) == 1, "typed control filters missed the projected grant"
        assert rows[0]["activity"] == "grant" and rows[0]["slot"] == "1"
        assert rows[0]["grant_channel"] == 9
        assert ask(client, "summary", view="frames", **DATES, **controls)["events"] == 1
        assert ask(client, "summary", view="frames", **DATES, grant="false")["events"] == 1
        assert ask(client, "summary", view="frames", **DATES, manufacturer=4)["events"] == 1


def topology_recording() -> data.Recording:
    made = trunked.recording("ex-site-broadcasts")
    made.heard("dmr", 1, decoded={
        "type": "short link control", "variant": "Capacity Plus", "service": "rest channel",
        "site": 2, "rest_slot": 7, "colour": 3, "registration_required": True,
    })  # fmt: skip
    made.heard("dmr", 2, decoded={
        "type": "CSBK", "variant": "Capacity Plus", "service": "neighbours", "site": 2,
        "rest_slot": 5, "colour": 3, "registration_required": False, "access_restricted": False,
        "neighbours": [{"site": 1, "rest_slot": 6, "text": trunked.HIDDEN}],
    })  # fmt: skip
    made.heard("dmr", 3, decoded={
        "type": "short link control", "variant": "Capacity Plus", "service": "rest channel",
        "site": 1, "rest_slot": 6, "colour": 3,
    }, channel=1)  # fmt: skip
    made.heard("dmr", 4, decoded={
        "type": "CSBK", "variant": "Capacity Plus", "service": "neighbours", "site": 2,
        "rest_slot": 99, "colour": 3, "protected": True,
    })  # fmt: skip
    network = [{"scheme": "tetra-network", "role": "network", "value": "1:2"}]
    made.heard("tetra", 4.5, channel=2, parties=network, decoded={
        "type": "sync", "mcc": 1, "mnc": 2, "colour_code": 9,
    })  # fmt: skip
    made.heard("tetra", 5, channel=2, parties=network, decoded={
        "type": "sysinfo", "location_area": 4, "main_carrier": 12, "band": 1, "offset": 1,
        "registration": True, "air_interface_encryption": True, "key_id": 111,
    })  # fmt: skip
    made.heard("tetra", 6, channel=2, parties=network, decoded={
        "type": "network-broadcast", "neighbours": [{"identifier": 3, "carrier": 15,
            "mcc": 1, "mnc": 2, "location_area": 8, "frequency_hz": 106_625_375}],
    })  # fmt: skip
    made.heard("tetra", 7, channel=2, parties=network, decoded={
        "type": "access-assign", "access_code_1": 0, "slot": 1,
    })  # fmt: skip
    return made


def test_trunked_sites_merge_clear_structural_broadcasts(world: World) -> None:
    trunked.install(world.pg, world.folder, topology_recording(), replica=True)
    client = world.browser()
    page = ask(client, "sites", **DATES)
    tetra, neighbour, site = page["sites"]
    assert not page["after"]
    assert (site["system"], site["site"], site["colour"], site["variant"]) == (
        "DMR",
        2,
        3,
        "Capacity Plus",
    )
    assert site["last_seen"] == "2025-01-05T00:00:02.000000Z"
    assert site["rest_slot"] == 5 and site["rest_hz"] == [data.TRUNKED]
    assert site["registration_required"] is False and site["access_restricted"] is False
    assert site["neighbours"] == [{"site": 1, "rest_slot": 6}]
    assert neighbour["rest_hz"] == [data.TRUNKED + 12_500]
    assert (tetra["system"], tetra["mcc"], tetra["mnc"], tetra["location_area"]) == (
        "TETRA",
        1,
        2,
        4,
    )
    assert tetra["registration"] is True and tetra["air_interface_encryption"] is True
    assert tetra["last_seen"] == "2025-01-05T00:00:07.000000Z"
    assert tetra["access_codes"] == [0]
    assert tetra["main_carrier"] == 12 and tetra["colour"] == 9
    assert {
        "site": 3,
        "frequency_hz": 106_625_375,
        "carrier": 15,
        "mcc": 1,
        "mnc": 2,
        "location_area": 8,
    }.items() <= tetra["neighbours"][0].items()
    assert "key_id" not in str(page) and trunked.HIDDEN not in str(page)
    [frame] = ask(client, "items", **DATES, system="TETRA", frame="network-broadcast")["items"]
    assert {
        "key": frame["key"],
        "recording": frame["recording"],
        "type": "network-broadcast",
    } in tetra["frames"]
    assert ask(client, "sites", **DATES, system="DMR", freq=data.TRUNKED)["sites"] == [site]


def test_trunked_sites_only_join_unambiguous_neighbour_reports(world: World) -> None:
    made = trunked.recording("ex-site-association")
    for at, channel, site in ((1, 0, 2), (2, 1, 4), (3, 1, 5)):
        made.heard("dmr", at, channel=channel, decoded={
            "type": "short link control", "variant": "Connect Plus", "service": "control channel",
            "network": 19, "site": site, "colour": 7,
        })  # fmt: skip
    for at, channel in ((4, 0), (5, 1)):
        made.heard("dmr", at, channel=channel, decoded={
            "type": "CSBK", "variant": "Connect Plus", "service": "adjacent sites",
            "neighbours": [3], "colour": 7,
        })  # fmt: skip
    trunked.install(world.pg, world.folder, made, replica=True)
    cards = {site.get("site"): site for site in ask(world.browser(), "sites", **DATES)["sites"]}
    assert cards[2]["control_hz"] == [data.TRUNKED]
    assert cards[2]["neighbours"] == cards[None]["neighbours"] == [{"site": 3}]
    assert cards[4]["neighbours"] == cards[5]["neighbours"] == []


def test_trunked_sites_keep_bounded_sections_frozen(world: World) -> None:
    made = trunked.recording("ex-site-sections")
    for at in range(201):
        made.heard("dmr", at, decoded={"type": "short link control", "site": int(at > 0)})
    trunked.install(world.pg, world.folder, made, replica=True)
    client = world.browser()
    page = ask(client, "sites", **DATES)
    assert page["after"] and [site["site"] for site in page["sites"]] == [1]
    late = trunked.recording("ex-site-late")
    late.heard("dmr", 0, decoded={"type": "short link control", "site": 2})
    trunked.install(world.pg, world.folder, late, replica=True)
    following = ask(client, "sites", **DATES, after=page["after"])
    assert following["marker"] == page["marker"] and not following["after"]
    assert [site["site"] for site in following["sites"]] == [0]


def test_trunked_sites_requires_a_frequency_plan_for_tetra_neighbours(world: World) -> None:
    made = trunked.recording("ex-neighbour-carriers")
    made.heard("tetra", 1, decoded={"type": "network-broadcast", "mcc": 1, "mnc": 2,
        "neighbours": [{"identifier": 3, "carrier": 15, "carrier_extension": 0x50},
                       {"identifier": 4, "carrier": 15}],
    })  # fmt: skip
    trunked.install(world.pg, world.folder, made, replica=True)
    [site] = ask(world.browser(), "sites", **DATES)["sites"]
    assert site["neighbours"] == [
        {"site": 3, "carrier": 15, "frequency_hz": 100_381_250},
        {"site": 4, "carrier": 15},
    ]


def test_trunked_sites_show_keyring_decoded_ras_site(world: World) -> None:
    made = trunked.recording("ex-ras-site")
    made.heard("dmr", 1, decoded={
        "type": "CSBK", "variant": "Capacity Plus", "service": "neighbours",
        "site": 4, "rest_slot": 8, "colour": 3, "access_restricted": True,
        "access_label": "EX-lab",
    })  # fmt: skip
    trunked.install(world.pg, world.folder, made, replica=True)
    client = world.browser()
    [site] = ask(client, "sites", **DATES)["sites"]
    assert (site["system"], site["site"], site["access_restricted"]) == ("DMR", 4, True)
    assert "EX-lab" not in str(site)


def test_decoded_weak_protection_is_visible_while_unknown_key_is_withheld(world: World) -> None:
    made = trunked.recording("ex-protection-tiers")
    made.heard("dmr", 1, decoded={
        "type": "CSBK", "protection": "obfuscated", "key_source": "default",
        "protected": True, "algorithm": "basic", "frame_hex": "99100c07165555000000c30b",
    })  # fmt: skip
    made.heard("dmr", 2, decoded={
        "type": "CSBK", "protected": True, "encrypted": True,
        "frame_hex": "00112233445566778899aabb",
    })  # fmt: skip
    trunked.install(world.pg, world.folder, made, replica=True)
    catch_up(world)
    client = world.browser()
    items = ask(client, "items", **DATES)["items"]
    by_t = {item["t"]: item for item in items}
    weak = client.get(
        f"/api/v1/items/{by_t['2025-01-05T00:00:01.000000Z']['key']}",
        params={"recording": by_t["2025-01-05T00:00:01.000000Z"]["recording"]},
    ).json()
    strong = client.get(
        f"/api/v1/items/{by_t['2025-01-05T00:00:02.000000Z']['key']}",
        params={"recording": by_t["2025-01-05T00:00:02.000000Z"]["recording"]},
    ).json()
    assert weak["encrypted"] is False
    assert "99100c07165555000000c30b" in str(weak) and "obfuscated" in str(weak)
    assert strong["encrypted"] is True
    assert "00112233445566778899aabb" not in str(strong)
