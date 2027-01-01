"""Load checked, invented radio events from the real harvest command into search."""

import numpy as np
import pytest
from scipy.signal import resample_poly

from airsweeper import cli
from airsweeper.harvest import replica
from airsweeper.synth.scene import write_scene
from tests.detectors.test_dvbt2_l1 import _signal as t2_signal
from tests.test_seaenergy_readers import _bulletin, _energy
from tests.viewer.test_edits import World, world
from tests.viewer.test_protocol_fields import _search
from tests.viewer.test_refresh import catch_up

pytest_plugins = ["tests.test_listen_search"]
__all__ = ["world"]


def test_seaenergy_harvest_projects_only_checked_fields(world: World):
    energy, _ = _energy(30)
    fixtures = (
        ("packet-navtex", _bulletin(False), 518_000, 12_000, 1200),
        ("packet-mains-energy", energy, 868_000_000, 640_000, 200_000),
        ("dvbt2-l1", resample_poly(t2_signal(post=1), 35, 32), 600_000_000, 10_000_000, 8_000_000),
    )
    for reader, iq, hz, rate, width in fixtures:
        source = world.folder / f"{reader}-samples"
        out = world.folder / f"{reader}-harvest"
        write_scene(source, "invented", iq.astype(np.complex64), hz, rate)
        assert (
            cli.main(
                [
                    "harvest",
                    "--data",
                    str(out),
                    "--retain",
                    "--jobs",
                    "1",
                    "--channel",
                    f"{hz}:{width}:{reader}",
                    str(source),
                ]
            )
            == 0
        )
        # World is a dedicated replica. Load each real harvest output as a
        # separate clip source; all three SQLite databases start at local ID 1.
        replica.clips(world.pg, "invented-" + reader, out / "harvest.db")

    assert world.pg.execute(
        "SELECT count(DISTINCT recording_id) FROM radio.harvest_source"
    ).fetchone() == (3,)
    assert world.pg.execute("""
        SELECT d.text, p.scheme, p.value, a.role FROM radio.document d
        JOIN radio.event_party a ON a.event_id=d.event_id JOIN radio.party p ON p.id=a.party_id
        WHERE p.scheme='navtex'
    """).fetchall() == [("TEST 5-3", "navtex", "X", "sender")]
    measured = world.pg.execute("""
        SELECT m.name, m.unit, m.value, p.value FROM radio.measurement m
        JOIN radio.party p ON p.id=m.party_id WHERE p.scheme='mains-energy' ORDER BY m.name
    """).fetchall()
    assert [(name, unit, device) for name, unit, _, device in measured] == [
        ("diverted_energy", "kWh", "6636321"),
        ("frequency", "Hz", "6636321"),
        ("voltage", "V", "6636321"),
    ]
    assert [value for _, _, value, _ in measured] == pytest.approx([0.0, 49.97, 230.2])
    assert world.pg.execute("""
        SELECT e.checked::text, e.fields #>> '{decoded,device_type}',
               e.fields #> '{decoded,frequency_hz}'
          FROM radio.event e JOIN radio.protocol p ON p.id=e.protocol_id
         WHERE p.name='mains-energy' AND e.kind='frame'
    """).fetchall() == [("passed", "eddi", 49.97)]
    assert world.pg.execute("""
        SELECT e.checked::text, e.kind::text, e.raw, e.fields #>> '{facts,cell_id}'
          FROM radio.event e JOIN radio.protocol p ON p.id=e.protocol_id WHERE p.name='dvb-t2'
    """).fetchall() == [("passed", "signal", None, "4660")]
    catch_up(world)
    client = world.browser()
    response = client.get("/api/v1/packets", params={"check": "passed"})
    assert response.status_code == 200, response.text
    packets = response.json()
    assert {"navtex", "mains-energy"} <= {item["type"] for item in packets["types"]}
    assert {"navtex", "mains-energy"} <= {
        item["type"] for item in packets["items"] if item["checked"] == "passed"
    }
    assert _search(client, "type:navtex b1_station:X text:TEST") == [("navtex", "message")]
    # Unlike bulletins and named signals, routine frames need explicit scope.
    mains_query = "type:mains-energy device_type:eddi frequency_hz:49.97"
    assert _search(client, mains_query) == []
    assert _search(client, f"kind:frame {mains_query}") == [("mains-energy", "frame")]
    assert _search(client, f"routine:yes {mains_query}") == [("mains-energy", "frame")]
    assert _search(client, "kind:frame type:mains-energy device_type:eddi frequency_hz:49.98") == []
    assert _search(client, "type:dvb-t2 facts.cell_id:4660") == [("dvb-t2", "signal")]
    assert _search(client, "type:dvb-t2 facts.cell_id:4661") == []
    assert _search(
        client, "kind:signal type:dvb-t2 facts.network_id:9029 facts.t2_system_id:13398"
    ) == [("dvb-t2", "signal")]
