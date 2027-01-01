"""Replay against the normal search loader, with invented wire bytes only."""

import json
import subprocess
import sys
from hashlib import sha256

import pytest
from psycopg.types.json import Jsonb

from airsweeper import listen_search, listen_store, telemetry_replay
from airsweeper.harvest import leases, replica
from airsweeper.synth.srd import mbus_format_b
from tests.viewer import data
from tests.viewer.data import trunked

pytest_plugins = ["tests.test_listen_search"]


def _wire(payload):
    return bytes(mbus_format_b(list(bytes.fromhex("44 7452 00000001 01 07 " + payload))))


@pytest.fixture(params=(False, True), ids=("ordinary", "monthly"))
def replay_copy(postgres, request):
    pg, dsn = postgres
    monthly = request.param
    if monthly:
        pg.execute(leases.SCHEMA, prepare=False)
        replica.initialise(pg)
    else:
        listen_search.initialise(pg)
    assert pg.execute("""SELECT relkind, to_regclass('radio.frame') IS NOT NULL
        FROM pg_class WHERE oid='radio.event'::regclass""").fetchone() == (
        "v" if monthly else "r",
        monthly,
    )
    return pg, dsn, monthly


def test_facts_withholds_unknown_key_and_consumes_verified_default_key():
    raw = _wire("7b 01 00 00 05 3412 7856 02130300")
    assert telemetry_replay._facts("wmbus", raw) is None
    unknown = {"decoded": {"frame_hex": raw.hex(), "security_mode": 5}}
    assert telemetry_replay._facts("wmbus", raw, unknown) is None
    verified = {
        "decoded": {
            "frame_hex": raw.hex(),
            "security_mode": 5,
            "key_source": "default",
            "measurements": [{"name": "volume_1", "value": 0.003, "unit": "m³"}],
        }
    }
    facts = telemetry_replay._facts("wmbus", raw, verified)
    assert facts == {
        "manufacturer_code": "TST",
        "medium_name": "water",
        "security_mode": 5,
        "key_source": "default",
        "measurements": [{"name": "volume_1", "value": 0.003, "unit": "m³"}],
    }


def test_replay_clear_frames(replay_copy, tmp_path):
    pg, dsn, monthly = replay_copy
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
    scope.heard("wmbus", 1.5, decoded={"frame_hex": good.hex(), "text": "Invented notice"})
    for at, raw in ((2, secured), (3, bad), (5, good)):
        scope.heard("wmbus", at, decoded={"frame_hex": raw.hex()})
    scope.heard("mbus-n-b", 4, decoded={"frame_hex": good.hex()})
    relay = bytes.fromhex("34 000002 0008 02 0264")
    relay += bytes([-sum(relay) % 256])
    scope.heard("ramses2", 4, decoded={"frame_hex": relay.hex()})
    other = trunked.recording("ex-replay-other")
    other.heard("wmbus", 1, decoded={"frame_hex": good.hex()})
    for recording in (scope, other):
        trunked.install(pg, tmp_path, recording, replica=monthly)
    listen_search.initialise(pg)
    frame_id, rec_id = pg.execute(
        "SELECT id,recording_id FROM radio.event WHERE fields#>>'{decoded,example}'='kept'"
    ).fetchone()
    assert pg.execute("SELECT kind,raw FROM radio.event WHERE kind='message'").fetchall() == [
        ("message", good)
    ]
    before = pg.execute("SELECT id,fields,raw FROM radio.event ORDER BY id").fetchall()
    command = [
        sys.executable,
        "-m",
        telemetry_replay.__name__,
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
    assert pg.execute("SELECT id,fields,raw FROM radio.event ORDER BY id").fetchall() == before
    refused = run(2, "--apply")
    assert refused.returncode == 1 and "frame limit exceeded" in refused.stderr
    assert pg.execute("SELECT id,fields,raw FROM radio.event ORDER BY id").fetchall() == before
    assert counts(run(3, "--apply")) == {"dry_run": False, **expected}
    rows = pg.execute(
        "SELECT id,fields-'clear_telemetry_replay',raw FROM radio.event ORDER BY id"
    ).fetchall()
    assert rows == before
    assert pg.execute(
        "SELECT id FROM radio.event WHERE fields ? 'clear_telemetry_replay'"
    ).fetchall() == [(frame_id,)]
    facts = pg.execute(
        "SELECT fields->'clear_telemetry_replay' FROM radio.event WHERE id=%s", (frame_id,)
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
        JOIN radio.event e ON e.id=m.event_id WHERE m.name='relay_demand_pct' AND e.raw=%s""",
        (relay,),
    ).fetchall() == [(50, "%", None)]


def _guard_command(dsn, recording, *action):
    return subprocess.run(
        [
            sys.executable,
            "-m",
            telemetry_replay.__name__,
            "--dsn-file",
            str(dsn),
            "--protocol",
            "wmbus",
            "--recording-id",
            str(recording),
            "--limit",
            "30",
            "--start",
            "2025-01-05T00:00:00Z",
            "--stop",
            "2025-01-05T00:01:00Z",
            *action,
        ],
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )


def test_replay_guard_rejects_marked_rows(replay_copy, tmp_path):
    pg, dsn, monthly = replay_copy
    scope = trunked.recording("ex-guard")
    # Every row has invented, CRC-valid clear bytes. Inject conflicting
    # historical envelope markers after the normal importer. There is no
    # protected payload in the fixture.
    marked = (
        {"protected": True},
        {"decoded": {"protected": True}},
        {"facts": {"protected": True}},
        {"encrypted": True},
        {"decoded": {"encrypted": True}},
        {"protected": "unknown"},
        {"partial_decode": {"reason": "repeat_only"}},
        {"decoded": {"partial_decode": None}},
        {"facts": {"partial_decode": False}},
        {"certainty": "uncertain"},
        {"decoded": {"certainty": "unconfirmed"}},
        {"metadata_only": True},
        {"decoded": {"complete": False}},
        {"decoded": {"payload_state": "incomplete"}},
        {"facts": {"payload_state": "protected"}},
        {"decoded": {"security_mode": 5}},
        {"facts": {"air_interface_encryption": True}},
        {"decoded": {"payload_checked": False}},
        {"passed": False},
        {"decoded": []},
    )
    for at in range(len(marked) + 3):
        scope.heard("wmbus", at, decoded={"frame_hex": _wire("78 02 6e 7b00").hex()})
    trunked.install(pg, tmp_path, scope, replica=monthly)
    frames = pg.execute("SELECT id,t,recording_id FROM radio.event ORDER BY t").fetchall()
    control, stamp, recording = frames[0]
    pg.execute(
        "UPDATE radio.event SET fields=fields || %s WHERE id=%s AND t=%s",
        (
            Jsonb(
                {
                    "protected": False,
                    "decoded": {"encrypted": False, "security_mode": 0, "complete": True},
                }
            ),
            control,
            stamp,
        ),
    )
    for (event, stamp, _), header in zip(frames[1:-2], marked, strict=True):
        pg.execute(
            "UPDATE radio.event SET fields=fields || %s WHERE id=%s AND t=%s",
            (Jsonb(header), event, stamp),
        )
    pg.execute("UPDATE radio.event SET encrypted=true WHERE id=%s AND t=%s", frames[-2][:2])
    pg.execute("UPDATE radio.event SET checked='failed' WHERE id=%s AND t=%s", frames[-1][:2])

    def revision():
        return pg.execute("SELECT revision FROM radio.dirty_recording").fetchone()[0]

    original = revision()
    expected = {"selected_frames": 1, "changed_frames": 1, "new_measurements": 1}
    report = _guard_command(dsn, recording)
    assert report.returncode == 0, report.stderr
    assert json.loads(report.stdout) == {"dry_run": True, **expected}, (
        "replay selected barred envelope metadata"
    )
    assert not pg.execute("SELECT 1 FROM radio.measurement").fetchall()
    assert revision() == original
    report = _guard_command(dsn, recording, "--apply")
    assert report.returncode == 0, report.stderr
    assert json.loads(report.stdout) == {"dry_run": False, **expected}
    updated = revision()
    assert updated != original, "replay did not invalidate the viewer summary"
    assert pg.execute(
        "SELECT id FROM radio.event WHERE fields ? 'clear_telemetry_replay'"
    ).fetchall() == [(control,)]
    assert pg.execute("SELECT event_id,name,value FROM radio.measurement").fetchall() == [
        (control, "heat_cost_allocation_1", 123)
    ]
    report = _guard_command(dsn, recording, "--apply")
    assert report.returncode == 0 and json.loads(report.stdout)["changed_frames"] == 0
    assert revision() == updated


def test_replay_guard_refuses_a_concurrent_reimport(replay_copy, tmp_path):
    pg, dsn, monthly = replay_copy
    scope = trunked.recording("ex-reimport")
    scope.heard("wmbus", 1, decoded={"frame_hex": _wire("78 02 6e 7b00").hex(), "example": "first"})
    path = tmp_path / "capture.db"
    owner = sha256(b"invented source").hexdigest()

    def sync(label):
        scope.rows[0][1]["decoded"]["example"] = label
        with listen_store.run(path, {}) as (db, run):
            listen_store.insert(db, run, data.AUDIO, scope.rows, scope.source)
        if monthly:
            listen_search.sync(
                pg, path, owner=owner, part="events", digest=sha256(label.encode()).hexdigest()
            )
        else:
            listen_search.sync(pg, path)

    sync("first")
    (recording,) = pg.execute("SELECT recording_id FROM radio.event").fetchone()
    with pg.transaction():
        sync("replacement")
        assert pg.execute("SELECT fields#>>'{decoded,example}' FROM radio.event").fetchall() == [
            ("replacement",)
        ]
        preview = _guard_command(dsn, recording)
        assert preview.returncode == 0 and json.loads(preview.stdout)["changed_frames"] == 1
        refused = _guard_command(dsn, recording, "--apply")
        assert refused.returncode == 1 and "search copy writer is busy" in refused.stderr, (
            "replay did not take the importer lock"
        )
        assert not pg.execute("SELECT 1 FROM radio.measurement").fetchall()
    for added in (1, 0):
        report = _guard_command(dsn, recording, "--apply")
        assert report.returncode == 0, report.stderr
        assert json.loads(report.stdout)["new_measurements"] == added
    assert pg.execute("""SELECT count(*) FROM radio.measurement m JOIN radio.event e ON e.id=m.event_id
        WHERE e.fields#>>'{decoded,example}'='replacement'""").fetchone() == (1,)
    sync("later")
    assert pg.execute("SELECT fields ? 'clear_telemetry_replay' FROM radio.event").fetchall() == [
        (False,)
    ]
    assert not pg.execute("SELECT 1 FROM radio.measurement").fetchall()
