"""Replay against the normal search loader, with invented wire bytes only."""

import json
import subprocess
import sys

from airsweeper import listen_search
from airsweeper.harvest import leases, replica
from airsweeper.synth.srd import mbus_format_b
from tests.viewer.data import trunked

pytest_plugins = ["tests.test_listen_search"]


def _wire(payload):
    return bytes(mbus_format_b(list(bytes.fromhex("44 7452 00000001 01 07 " + payload))))


def test_replay_clear_frames(postgres, tmp_path):
    pg, dsn = postgres
    pg.execute(leases.SCHEMA, prepare=False)
    replica.initialise(pg)
    good = _wire("78 02 13 0300 02 6e 7b00")
    secured = _wire("7b 01 00 00 05 3412 7856 02130300")
    bad = good[:-1] + bytes([good[-1] ^ 1])
    scope = trunked.recording("ex-replay")
    device = {"scheme": "wmbus", "value": "EX-Meter", "role": "device"}
    scope.heard(
        "wmbus",
        1,
        decoded={"frame_hex": good.hex(), "example": "kept"},
        parties=[device],
        measurements=[{"name": "volume_1", "value": 9, "unit": "m³"}],
    )
    for at, raw in ((2, secured), (3, bad), (5, good)):
        scope.heard("wmbus", at, decoded={"frame_hex": raw.hex()})
    scope.heard("mbus-n-b", 4, decoded={"frame_hex": good.hex()})
    relay = bytes.fromhex("34 000002 0008 02 0264")
    relay += bytes([-sum(relay) % 256])
    scope.heard("ramses2", 4, decoded={"frame_hex": relay.hex()})
    other = trunked.recording("ex-replay-other")
    other.heard("wmbus", 1, decoded={"frame_hex": good.hex()})
    for recording in (scope, other):
        trunked.install(pg, tmp_path, recording, replica=True)
    listen_search.initialise(pg)
    frame_id, rec_id = pg.execute(
        "SELECT id,recording_id FROM radio.frame WHERE fields#>>'{decoded,example}'='kept'"
    ).fetchone()
    before = pg.execute("SELECT id,fields,raw FROM radio.frame ORDER BY id").fetchall()
    command = [
        sys.executable,
        "-m",
        "airsweeper.viewer.telemetry_replay",
        "--dsn-file",
        str(dsn),
        "--recording-id",
        str(rec_id),
        "--start",
        "2025-01-05T00:00:00Z",
        "--stop",
        "2025-01-05T00:00:05Z",
    ]

    def run(limit, *args, protocol="wmbus"):
        return subprocess.run(
            [*command, "--protocol", protocol, "--limit", str(limit), *args],
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )

    def counts(run_result):
        assert run_result.returncode == 0, run_result.stderr
        return json.loads(run_result.stdout)

    expected = {"selected_frames": 3, "changed_frames": 1, "new_measurements": 1}
    assert counts(run(3)) == {"dry_run": True, **expected}
    assert pg.execute("SELECT id,fields,raw FROM radio.frame ORDER BY id").fetchall() == before
    refused = run(2, "--apply")
    assert refused.returncode == 1 and "frame limit exceeded" in refused.stderr
    assert pg.execute("SELECT id,fields,raw FROM radio.frame ORDER BY id").fetchall() == before
    assert counts(run(3, "--apply")) == {"dry_run": False, **expected}
    rows = pg.execute(
        "SELECT id,fields-'clear_telemetry_replay',raw FROM radio.frame ORDER BY id"
    ).fetchall()
    assert rows == before
    assert pg.execute(
        "SELECT id FROM radio.frame WHERE fields ? 'clear_telemetry_replay'"
    ).fetchall() == [(frame_id,)]
    facts = pg.execute(
        "SELECT fields->'clear_telemetry_replay' FROM radio.frame WHERE id=%s", (frame_id,)
    ).fetchone()[0]
    assert facts["manufacturer_code"] == "TST" and facts["medium_name"] == "water"
    assert "raw" not in facts and "address" not in facts and "body_hex" not in facts
    assert pg.execute(
        """SELECT m.name,m.value,m.unit,p.value FROM radio.measurement m
        JOIN radio.party p ON p.id=m.party_id WHERE m.event_id=%s ORDER BY m.name""",
        (frame_id,),
    ).fetchall() == [
        ("heat_cost_allocation_2", 123, "HCA", "EX-Meter"),
        ("volume_1", 9, "m³", "EX-Meter"),
    ]
    assert counts(run(3, "--apply")) == {
        "dry_run": False,
        "selected_frames": 3,
        "changed_frames": 0,
        "new_measurements": 0,
    }
    assert counts(run(1, "--apply", protocol="ramses2")) == {
        "dry_run": False,
        "selected_frames": 1,
        "changed_frames": 1,
        "new_measurements": 1,
    }
    assert pg.execute(
        """SELECT m.value, m.unit, m.party_id FROM radio.measurement m
        JOIN radio.frame f ON f.id=m.event_id WHERE m.name='relay_demand_pct' AND f.raw=%s""",
        (relay,),
    ).fetchall() == [(50, "%", None)]
