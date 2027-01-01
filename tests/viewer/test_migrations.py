"""Migration and readiness through separate loader, editor and reader roles."""

from __future__ import annotations

import asyncio
import hashlib
import shutil
import time

import pytest

from airsweeper import cli, listen_search
from airsweeper.config import load
from airsweeper.viewer import jobs, migrate, worker
from airsweeper.viewer.db import Database
from airsweeper.viewer.settings import resolve
from tests.viewer.data import servers
from tests.viewer.test_edits import World, world

pytest_plugins = ["tests.test_listen_search"]
__all__ = ["world"]


@pytest.fixture
def earlier(world: World) -> World:
    """The tracked layout and queue before the last-load migration."""
    pg = world.pg
    pg.execute("DROP TABLE radio.harvest_pass")
    pg.execute("ALTER TABLE radio.harvest_job DROP COLUMN last_loaded")
    pg.execute("DELETE FROM radio.migration WHERE name='0105_last-loaded'")
    owner = world.folder / "upgrade.dsn"
    owner.write_text(servers.reader(pg, (world.folder / "local").read_text()))
    owner.chmod(0o600)
    pg.execute(f"ALTER TABLE radio.harvest_job OWNER TO {servers.READER}")
    pg.execute(f"GRANT INSERT ON radio.migration TO {servers.READER}")
    world.config.write_text(
        world.config.read_text() + "upgrade_dsn_file='upgrade.dsn'\nupgrade_volume='.'\n"
    )
    return world


@pytest.mark.parametrize(
    ("fault", "reason"),
    [
        ("space", None),
        ("offline", "manual upgrade required"),
        ("owner", None),
        ("checksum", "migration checksum mismatch"),
        ("unknown", "unknown migration"),
        ("partial", None),
    ],
)
def test_upgrade_refuses_unsafe_start(
    earlier: World,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    fault: str,
    reason: str | None,
) -> None:
    pg = earlier.pg
    if fault == "space":
        almost_full = shutil.disk_usage(earlier.folder)._replace(free=1)
        monkeypatch.setattr(shutil, "disk_usage", lambda volume: almost_full)
    elif fault == "offline":
        folder = shutil.copytree(migrate._FOLDER, earlier.folder / "sql")
        monkeypatch.setattr(migrate, "_FOLDER", folder)
        (folder / "radio" / "9999_offline.sql").write_text("CREATE TABLE radio.offline(id int)")
    elif fault == "partial":
        pg.execute("ALTER TABLE viewer_derived.loaded DROP COLUMN recording CASCADE")
    elif fault == "owner":
        (earlier.folder / "upgrade.dsn").write_text((earlier.folder / "local").read_text())
    elif fault == "unknown":
        pg.execute("UPDATE viewer.migration SET name='9999_invented' WHERE name='0004_edits'")
    else:
        pg.execute("UPDATE viewer.migration SET checksum=repeat('0',64) WHERE name='0004_edits'")
    earlier.settings = resolve(load(earlier.config).viewer, earlier.folder)
    client = earlier.browser()
    assert _settled(client) == "upgrade_failed"
    response = client.get("/readyz")
    assert response.status_code == 503
    assert "9999_invented" not in caplog.text + response.text
    if reason:
        assert reason not in response.text
        assert reason in caplog.messages, "missing safe upgrade reason"
    assert (
        pg.execute("SELECT name FROM radio.migration WHERE name='0105_last-loaded'").fetchall()
        == []
    )
    assert pg.execute("SELECT to_regclass('radio.offline')").fetchone() == (None,)


def test_upgrade_rejects_conflicting_column(earlier: World) -> None:
    pg = earlier.pg
    pg.execute("ALTER TABLE radio.harvest_job ADD COLUMN last_loaded text")
    earlier.settings = resolve(load(earlier.config).viewer, earlier.folder)
    assert _settled(earlier.browser()) == "upgrade_failed", "accepted incompatible queue column"
    assert (
        pg.execute("SELECT name FROM radio.migration WHERE name='0105_last-loaded'").fetchall()
        == []
    )
    with pytest.raises(ValueError, match="last_loaded"):
        listen_search.initialise(pg)


def test_upgrade_blocks_edits_until_verified(earlier: World) -> None:
    pg = earlier.pg
    # A current ledger alone must not open the gate.
    listen_search.initialise(pg)
    earlier.settings = resolve(load(earlier.config).viewer, earlier.folder)
    body = {"kind": "name", "subject": "sensor::EX-101", "value": "Example"}
    with pg.transaction():
        pg.execute("SELECT pg_advisory_xact_lock(119323301)")
        waiting = earlier.browser()
        assert waiting.get("/readyz").json()["error"]["code"] == "upgrading"
        assert waiting.post("/api/v1/changes", json=body).status_code == 503
    assert _settled(waiting) == "ready"
    (earlier.folder / "upgrade.dsn").write_text((earlier.folder / "local").read_text())
    failed = earlier.browser()
    assert _settled(failed) == "upgrade_failed"
    assert failed.post("/api/v1/changes", json=body).status_code == 503
    assert pg.execute("SELECT count(*) FROM viewer.change_set").fetchone() == (0,)
    assert waiting.post("/api/v1/changes", json=body).status_code == 200


def _remove_shapes(world: World) -> None:
    world.pg.execute("""ALTER TABLE viewer_derived.unknown_signal DROP COLUMN occupied_hz, DROP COLUMN line_hz;
        DELETE FROM viewer_derived.migration WHERE name='0108_unknown-shape'""")


def test_upgrade_starts_worker(earlier: World) -> None:
    """The real viewer command must still launch its limited worker after upgrading."""
    pg = earlier.pg
    _remove_shapes(earlier)
    pg.execute("INSERT INTO viewer.job(kind,spec,cancel) VALUES('edit','{}',true)")
    # Pass the existing editor file in the configuration. The helper's edit
    # argument would run a manual migration before starting the command.
    more = "edit_dsn_file='edit.dsn'\nupgrade_dsn_file='upgrade.dsn'\nupgrade_volume='.'\n"
    with servers.viewer(earlier.folder, earlier.settings.read_dsn, more):
        assert pg.execute("SELECT last_loaded FROM radio.harvest_job").fetchall() == []
        assert (
            pg.execute("SELECT occupied_hz,line_hz FROM viewer_derived.unknown_signal").fetchall()
            == []
        )
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            if pg.execute("SELECT state FROM viewer.job WHERE kind='edit'").fetchone() == (
                "cancelled",
            ):
                return
            time.sleep(0.1)
        pytest.fail("worker did not process the cancellation after upgrading")


def test_upgrade_on_start(earlier: World, caplog: pytest.LogCaptureFixture) -> None:
    """Two viewers starting together with work pending for both owners."""
    world = earlier
    pg = world.pg
    _remove_shapes(world)
    assert world.browser().get("/readyz").status_code == 503
    world.settings = resolve(load(world.config).viewer, world.folder)
    # Interrupt between DDL and its ledger entry. Neither may survive.
    pg.execute("""CREATE FUNCTION radio.interrupt() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN RAISE EXCEPTION 'invented interruption'; END $$;
        CREATE TRIGGER interrupt BEFORE INSERT ON radio.migration
        FOR EACH ROW EXECUTE FUNCTION radio.interrupt()""")
    failed = world.browser()
    assert failed.get("/healthz").status_code == 200
    assert _settled(failed) == "upgrade_failed"
    assert "invented interruption" not in caplog.text + failed.get("/readyz").text
    assert "RaiseException" not in caplog.text
    assert pg.execute("""SELECT count(*) FROM information_schema.columns WHERE table_schema='radio'
        AND table_name='harvest_job' AND column_name='last_loaded'""").fetchone() == (0,)
    pg.execute("DROP TRIGGER interrupt ON radio.migration")
    # Hold the same transaction lock a loader would take until both starts overlap.
    with pg.transaction():
        pg.execute("SELECT pg_advisory_xact_lock(119323301)")
        viewers = [world.browser(), world.browser()]
        for client in viewers:
            assert client.get("/healthz").status_code == 200
            assert client.get("/readyz").json()["error"]["code"] == "upgrading"
    for client in viewers:
        assert _settled(client) == "ready"
        assert client.get("/api/v1/changes").status_code == 200
    assert pg.execute("SELECT last_loaded FROM radio.harvest_job").fetchall() == []
    assert pg.execute(
        "SELECT name FROM radio.migration WHERE name='0105_last-loaded'"
    ).fetchall() == [("0105_last-loaded",)]
    assert (
        pg.execute("SELECT occupied_hz,line_hz FROM viewer_derived.unknown_signal").fetchall() == []
    )
    assert pg.execute(
        "SELECT name FROM viewer_derived.migration WHERE name='0108_unknown-shape'"
    ).fetchall() == [("0108_unknown-shape",)]


def test_upgrade_splits_writer_transactions(
    earlier: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    pg = earlier.pg
    folder = shutil.copytree(migrate._FOLDER, earlier.folder / "sql")
    monkeypatch.setattr(migrate, "_FOLDER", folder)
    name = "9999_fixture"
    body = b"ALTER TABLE viewer_derived.unknown_signal ADD COLUMN fixture_shape real"
    checksum = hashlib.sha256(body).hexdigest()
    (folder / "derived" / f"{name}.sql").write_bytes(body)
    monkeypatch.setitem(migrate._ONLINE, "derived", {name: checksum})
    earlier.settings = resolve(load(earlier.config).viewer, earlier.folder)
    pg.execute("""CREATE FUNCTION viewer_derived.interrupt() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN RAISE EXCEPTION 'invented interruption'; END $$;
        CREATE TRIGGER interrupt AFTER INSERT ON viewer_derived.migration
        FOR EACH ROW EXECUTE FUNCTION viewer_derived.interrupt()""")
    blocked = earlier.browser()
    assert _settled(blocked) == "upgrade_failed"
    assert blocked.get("/api/v1/changes").status_code == 503
    assert pg.execute(
        "SELECT name FROM radio.migration WHERE name='0105_last-loaded'"
    ).fetchone() == ("0105_last-loaded",), "radio phase did not commit before editor phase"
    ledger = "SELECT checksum FROM viewer_derived.migration WHERE name=%s"
    assert pg.execute(ledger, (name,)).fetchone() is None
    assert pg.execute("""SELECT count(*) FROM information_schema.columns
        WHERE table_schema='viewer_derived' AND table_name='unknown_signal'
        AND column_name='fixture_shape'""").fetchone() == (0,)
    pg.execute("DROP TRIGGER interrupt ON viewer_derived.migration")
    client = earlier.browser()
    assert _settled(client) == "ready"
    assert client.get("/api/v1/changes").status_code == 200
    assert pg.execute(ledger, (name,)).fetchone() == (checksum,)


def _settled(client) -> str:
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        reply = client.get("/readyz").json()
        if "status" in reply:
            return reply["status"]
        if reply["error"]["code"] != "upgrading":
            return reply["error"]["code"]
        time.sleep(0.02)
    pytest.fail("upgrade did not finish")


def test_startup_gate_requests(world: World) -> None:
    pg = world.pg
    saved = pg.execute(
        "SELECT checksum FROM viewer_derived.migration WHERE name='0006_summaries'"
    ).fetchone()
    pg.execute(
        "UPDATE viewer_derived.migration SET checksum=repeat('0',64) WHERE name='0006_summaries'"
    )
    client = world.browser()
    assert client.get("/healthz").status_code == 200
    body = {"kind": "name", "subject": "sensor::EX-101", "value": "Example"}
    write = client.post("/api/v1/changes", json=body, headers={"Idempotency-Key": "probe"})
    history = client.get("/api/v1/changes")
    assert (write.status_code, history.status_code) == (503, 503)
    assert write.json()["error"]["code"] == "wrong_schema"
    assert pg.execute("SELECT count(*) FROM viewer.change_set").fetchone() == (0,)
    assert pg.execute("SELECT count(*) FROM viewer.idempotency").fetchone() == (0,)
    assert client.get("/readyz").status_code == 503
    assert client.get("/api/v1/health").json()["database"]["state"] == "unavailable"
    pg.execute("UPDATE viewer_derived.migration SET checksum=%s WHERE name='0006_summaries'", saved)
    assert (
        client.post("/api/v1/changes", json=body, headers={"Idempotency-Key": "probe"}).status_code
        == 200
    )
    assert pg.execute("SELECT count(*) FROM viewer.change_set").fetchone() == (1,)


def test_startup_gate_worker(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    pg = world.pg
    pg.execute("INSERT INTO viewer.job(kind,spec) VALUES('probe','{}')")
    pg.execute("DELETE FROM viewer.migration WHERE name='0004_edits'")
    ticks = []

    async def exercise() -> None:
        lanes = worker._Lanes(world.settings)
        ran = asyncio.Event()

        async def tick(db: Database) -> None:
            ticks.append("started")
            await ran.wait()
            lanes.stop.set()

        async def step(conn, job: jobs.Job) -> bool:
            ran.set()
            return True

        monkeypatch.setattr(jobs, "TICKS", [(60, tick)])
        monkeypatch.setattr(jobs, "HANDLERS", {"probe": ("quick", step)})
        await asyncio.wait_for(lanes.all(), 8)

    asyncio.run(exercise())
    assert pg.execute("SELECT state,tries FROM viewer.job").fetchone() == ("waiting", 0)
    assert not ticks


def test_detached_start_rechecks_the_replacement(world: World) -> None:
    world.pg.execute("DROP SCHEMA radio CASCADE")
    client = world.browser()
    assert client.get("/readyz").status_code == 503
    reply = client.get("/api/v1/summary/channels")
    assert reply.status_code == 503
    assert reply.json()["error"]["code"] == "no_copy"
    assert reply.json()["error"]["retry"] is True

    world.pg.execute("CREATE SCHEMA radio")
    world.build()
    world.pg.execute("UPDATE radio.migration SET checksum=repeat('0',64)")
    # No readiness probe between requests: the detached read must not have opened the gate.
    assert client.get("/api/v1/changes").json()["error"]["code"] == "wrong_schema"
    body = {"kind": "name", "subject": "sensor::EX-101", "value": "Example"}
    assert client.post("/api/v1/changes", json=body).status_code == 503
    assert world.pg.execute("SELECT count(*) FROM viewer.change_set").fetchone() == (0,)


def test_missing_migration_blocks_readiness(world: World) -> None:
    client = world.browser()
    assert client.get("/readyz").status_code == 200
    world.pg.execute("DELETE FROM viewer_derived.migration WHERE name='0006_summaries'")
    reply = client.get("/readyz")
    assert reply.status_code == 503
    assert reply.json()["error"]["code"] == "wrong_schema"


def test_later_release(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    folder = shutil.copytree(migrate._FOLDER, world.folder / "sql")
    monkeypatch.setattr(migrate, "_FOLDER", folder)
    client = world.browser()
    upgrade = folder / "edit" / "9999_example.sql"
    statement = b"CREATE TABLE example(word text); INSERT INTO example(word) VALUES ('kept');"
    upgrade.write_bytes(statement)
    assert client.get("/readyz").status_code == 503
    args = ["viewer", "migrate", "--config", str(world.config)]
    assert cli.main(args) == cli.OK
    assert cli.main(args) == cli.OK
    assert world.pg.execute("SELECT word FROM viewer.example").fetchall() == [("kept",)]
    assert world.pg.execute(
        "SELECT checksum FROM viewer.migration WHERE name='9999_example'"
    ).fetchone() == (hashlib.sha256(statement).hexdigest(),)
    assert client.get("/readyz").status_code == 200

    upgrade.write_bytes(statement + b"\n")
    assert client.get("/readyz").status_code == 503
    assert cli.main(args) == cli.FAILED
    upgrade.unlink()
    assert cli.main(args) == cli.FAILED
    assert client.get("/readyz").status_code == 503
    assert world.pg.execute("SELECT word FROM viewer.example").fetchall() == [("kept",)]


def test_refuse_untracked_radio(postgres) -> None:
    pg, _ = postgres
    pg.execute(
        "CREATE TABLE radio.search_version(version int); INSERT INTO radio.search_version(version) VALUES (1)"
    )
    with pytest.raises(ValueError, match="radio"):
        listen_search.initialise(pg)
    assert pg.execute(
        "SELECT to_regclass('radio.event'),to_regclass('radio.migration')"
    ).fetchone() == (None, None)


@pytest.mark.parametrize(
    "damage",
    [
        "DROP TABLE IF EXISTS radio.encrypted_copy",
        "DROP TRIGGER IF EXISTS encrypted_copy ON radio.call",
        "ALTER TABLE radio.call DISABLE TRIGGER USER",
    ],
)
def test_missing_copy_marks(world: World, damage: str) -> None:
    world.pg.execute(damage)
    assert world.browser().get("/readyz").status_code == 503
    with pytest.raises(ValueError, match="copy marks"):
        listen_search.initialise(world.pg)
    with pytest.raises(ValueError, match="copy marks"):
        migrate.migrate(world.settings)


def test_radio_drift(world: World) -> None:
    world.pg.execute("UPDATE radio.migration SET checksum=repeat('0',64)")
    with pytest.raises(ValueError, match="checksum"):
        listen_search.initialise(world.pg)
    with pytest.raises(ValueError, match="checksum"):
        migrate.migrate(world.settings)
    assert world.browser().get("/readyz").status_code == 503


def test_loader_upgrade_and_control(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    pg = world.pg
    pg.execute("CREATE SCHEMA control; GRANT USAGE ON SCHEMA control TO example_read")
    listen_search.initialise(pg)
    pg.execute("GRANT SELECT ON control.migration TO example_read")
    client = world.browser()
    assert client.get("/readyz").status_code == 200
    folder = shutil.copytree(migrate._FOLDER, world.folder / "sql")
    monkeypatch.setattr(migrate, "_FOLDER", folder)
    (folder / "control").mkdir(exist_ok=True)
    (folder / "control" / "9999_example.sql").write_text("CREATE TABLE example(id int)")
    script = folder / "radio" / "9999_example.sql"
    script.write_text("CREATE TABLE example(id int)")
    assert client.get("/readyz").status_code == 503
    listen_search.initialise(pg)
    assert pg.execute("SELECT count(*) FROM radio.example,control.example").fetchone() == (0,)
    assert client.get("/readyz").status_code == 200
    script.unlink()
    (folder / "control" / "9999_extra.sql").write_text("CREATE TABLE extra(id int)")
    with pytest.raises(ValueError, match="missing migration"):
        listen_search.initialise(pg)
    assert pg.execute("SELECT to_regclass('control.extra')").fetchone() == (None,)


def test_refuse_old_viewer_without_partial_upgrade(world: World) -> None:
    pg = world.pg
    pg.execute(
        "DROP SCHEMA viewer CASCADE; ALTER TABLE viewer_derived.migration DROP COLUMN checksum"
    )
    with pytest.raises(ValueError, match="unsupported viewer_derived"):
        migrate.migrate(world.settings)
    assert pg.execute("SELECT to_regnamespace('viewer')").fetchone() == (None,)
    assert world.browser().get("/readyz").status_code == 503


def test_schema_owner_without_database_create(postgres) -> None:
    pg, _ = postgres
    pg.execute("CREATE ROLE example_edit; ALTER SCHEMA radio OWNER TO example_edit")
    with pg.transaction():
        pg.execute("SET LOCAL ROLE example_edit")
        listen_search.initialise(pg)
        assert pg.execute("SHOW lock_timeout").fetchone() == ("10s",)
        assert pg.execute("SELECT count(*) FROM radio.event").fetchone() == (0,)
        assert pg.execute("SELECT to_regnamespace('control')").fetchone() == (None,)


def test_refuse_partial_signal_layout(world: World) -> None:
    world.pg.execute("ALTER TABLE radio.signal_shape DROP COLUMN evidence")
    with pytest.raises(ValueError, match="unsupported radio signal layout"):
        listen_search.initialise(world.pg)
    assert world.browser().get("/readyz").status_code == 503


def test_incomplete_restore(world: World) -> None:
    world.pg.execute("ALTER TABLE viewer_derived.loaded DROP COLUMN recording CASCADE")
    assert world.browser().get("/readyz").status_code == 503
