"""Run explicitly with the full repository history, once per database CI group."""

from __future__ import annotations

import os
import re
import subprocess
import sys
import tarfile
from pathlib import Path

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import make_conninfo
from starlette.testclient import TestClient

from airsweeper.config import load
from airsweeper.viewer.app import create_app
from airsweeper.viewer.settings import Settings, resolve
from tests.viewer.data import servers
from tests.viewer.test_migrations import _settled

pytest_plugins = ["tests.test_listen_search"]

# Last main without 0105. Exercise actual DDL even on otherwise identical layouts.
_BEFORE_LAST_LOAD = "be2b7867d9a41b9b3c9ef91fcc746ed38eaa8b28"


def _source(folder: Path, revision: str) -> Path:
    assert re.fullmatch("[0-9a-f]{40}", revision)
    archive = folder / "source.tar"
    subprocess.run(
        ["git", "archive", "-o", str(archive), revision, "src/airsweeper"], check=True, timeout=60
    )
    with tarfile.open(archive) as files:
        files.extractall(folder, filter="data")
    return folder / "src"


def _service(folder: Path, source: Path, phase: str) -> None:
    script = Path(__file__).with_name("rolling_service.py")
    subprocess.run(
        [sys.executable, "-P", script, source, folder, phase],
        env={**os.environ, "PYTHONPATH": str(source)},
        check=True,
        timeout=60,
    )


def _history(pg) -> list:
    return pg.execute("""SELECT 'radio',* FROM radio.migration
        UNION ALL SELECT 'control',* FROM control.migration
        UNION ALL SELECT 'viewer',* FROM viewer.migration
        UNION ALL SELECT 'derived',* FROM viewer_derived.migration ORDER BY 1,2""").fetchall()


def _old_phase(before: list, after: list) -> str:
    added = set(after) - set(before)
    if not added:
        return "old"
    return (
        "incompatible"
        if any(row[0] in ("radio", "control") for row in added)
        else "incompatible-viewer"
    )


def _interrupt_each(
    pg, settings: Settings, before: list, source: Path, folder: Path
) -> tuple[int, list[str]]:
    # Sequence advances survive rollback. On attempt N, interrupt after ledger
    # insert N. An unrelated startup failure must not count as an interruption.
    pg.execute(f"""CREATE SEQUENCE public.countdown INCREMENT -1 MINVALUE 1 MAXVALUE 1000;
        GRANT USAGE ON SEQUENCE public.countdown TO {servers.READER}, example_edit;
        CREATE FUNCTION public.interrupt() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF nextval('public.countdown') = 1 THEN
                RAISE EXCEPTION 'invented interruption';
            END IF;
            RETURN NEW;
        END $$""")
    for schema in ("radio", "control", "viewer", "viewer_derived"):
        pg.execute(
            sql.SQL("""CREATE TRIGGER interrupt AFTER INSERT ON {}.migration
            FOR EACH ROW EXECUTE FUNCTION public.interrupt()""").format(sql.Identifier(schema))
        )
    expected = []
    previous = before
    for attempt in range(1, 1001):
        # A failed editor can leave earlier loader migrations committed. Don't
        # count them again when targeting the next ledger insert.
        offset = attempt - (len(previous) - len(before))
        pg.execute("SELECT setval('public.countdown', %s, false)", (offset,))
        with TestClient(create_app(settings), "http://localhost") as client:
            result = _settled(client)
            if result == "ready":
                return attempt - 1, expected
            assert result == "upgrade_failed"
            assert pg.execute("SELECT last_value,is_called FROM public.countdown").fetchone() == (
                1,
                True,
            )
            after = _history(pg)
            added = set(after) - set(previous)
            assert set(previous) <= set(after)
            # A newly committed loader phase is only possible when the interruption
            # was in the editor phase, which must have rolled back every change.
            assert len(added) < offset
            assert all(schema in ("radio", "control") for schema, *_ in added)
            if not added:
                assert after == previous
            assert client.get("/healthz").status_code == 200
            assert client.get("/api/v1/changes").status_code == 503
        phase = _old_phase(before, after)
        if phase == "old":
            phase = f"retry{attempt}"
            expected.append(phase)
        _service(folder, source, phase)
        assert _history(pg) == after
        previous = after
    pytest.fail("upgrade did not converge")


# v0.6.0 predates the viewer and checksum ledgers. Run its actual search DDL.
_RELEASE = "92bec70ac7ecdf60c823901d78fe886df463de5e"


@pytest.mark.parametrize(
    "layout", ["marked", "release", "populated", "drift", "indexed", "bare", "both"]
)
def test_search_template_start(postgres, tmp_path: Path, caplog, layout: str) -> None:
    pg, local = postgres
    pg.execute(f"""CREATE ROLE example_read LOGIN; CREATE ROLE {servers.READER} LOGIN;
        ALTER SCHEMA radio OWNER TO {servers.READER};
        GRANT USAGE ON SCHEMA radio TO example_read;
        ALTER DEFAULT PRIVILEGES FOR ROLE {servers.READER} IN SCHEMA radio
            GRANT SELECT ON TABLES TO example_read""")
    for name, role in [("read", "example_read"), ("loader", servers.READER)]:
        path = tmp_path / f"{name}.dsn"
        path.write_text(make_conninfo(local.read_text(), user=role))
        path.chmod(0o600)
    source = Path("src") if layout == "marked" else _source(tmp_path, _RELEASE)
    with psycopg.connect((tmp_path / "loader.dsn").read_text()) as owner:
        owner.execute("SET search_path=radio,public")
        scripts = ["search"]
        if layout in ("marked", "indexed", "both"):
            scripts.append("indexes")
        if layout in ("release", "populated", "drift", "both"):
            scripts.append("replica")
        for script in scripts:
            owner.execute(
                (source / "airsweeper" / f"listen_{script}.sql").read_bytes(), prepare=False
            )
        if layout == "populated":
            owner.execute("INSERT INTO radio.protocol(name,family) VALUES ('example','kept')")
        if layout == "drift":
            owner.execute("ALTER TABLE radio.batch ALTER COLUMN rows TYPE text")
    config = tmp_path / "viewer.toml"
    config.write_text("[viewer]\nread_dsn_file='read.dsn'\n")
    ledger = "SELECT to_regclass('radio.migration')"
    with TestClient(create_app(resolve(load(config).viewer, tmp_path)), "http://localhost") as off:
        assert off.get("/readyz").status_code == 503
        assert pg.execute(ledger).fetchone() == (None,)
    config.write_text(config.read_text() + "upgrade_dsn_file='loader.dsn'\nupgrade_volume='.'\n")
    settings = resolve(load(config).viewer, tmp_path)
    if layout == "marked":
        grants = f"ALTER DEFAULT PRIVILEGES FOR ROLE {servers.READER} IN SCHEMA radio "
        pg.execute(grants + "REVOKE SELECT ON TABLES FROM example_read")
        with TestClient(create_app(settings), "http://localhost") as denied:
            assert _settled(denied) == "upgrade_failed"
            assert pg.execute(ledger).fetchone() == (None,)
            assert pg.execute("SELECT to_regclass('radio.search_version')").fetchone() == (None,)
        pg.execute(grants + "GRANT SELECT ON TABLES TO example_read")
    for _ in range(2):
        with TestClient(create_app(settings), "http://localhost") as client:
            if layout in ("populated", "drift"):
                assert _settled(client) == "upgrade_failed"
                assert pg.execute(ledger).fetchone() == (None,)
                assert pg.execute("SELECT version FROM radio.search_version").fetchall() == [(1,)]
                if layout == "populated":
                    assert pg.execute("SELECT family FROM radio.protocol").fetchall() == [("kept",)]
                assert "separate import" in caplog.text
            else:
                assert _settled(client) == "ready", "empty search template did not start"
                assert client.get("/").status_code == 200
                assert pg.execute("SELECT observed_encrypted FROM radio.call").fetchall() == []


@pytest.mark.parametrize("baseline", ["previous", "before-last-load"])
def test_rolling_start(postgres, tmp_path: Path, baseline: str) -> None:
    previous = os.environ["UPGRADE_BASE"] if baseline == "previous" else _BEFORE_LAST_LOAD
    source = _source(tmp_path, previous)
    pg, local = postgres
    pg.execute(f"""CREATE ROLE example_read LOGIN; CREATE ROLE example_edit LOGIN;
        CREATE ROLE {servers.READER} LOGIN;
        ALTER SCHEMA radio OWNER TO {servers.READER};
        CREATE SCHEMA control AUTHORIZATION {servers.READER};
        GRANT CREATE ON DATABASE one_test TO example_edit""")
    for name, role in [
        ("read", "example_read"),
        ("edit", "example_edit"),
        ("loader", servers.READER),
    ]:
        path = tmp_path / f"{name}.dsn"
        path.write_text(make_conninfo(local.read_text(), user=role))
        path.chmod(0o600)
    config = tmp_path / "viewer.toml"
    config.write_text("[viewer]\nread_dsn_file='read.dsn'\nedit_dsn_file='edit.dsn'\n")
    _service(tmp_path, source, "install")
    before = _history(pg)
    settings = resolve(load(config).viewer, tmp_path)
    with TestClient(create_app(settings), "http://localhost") as off:
        if baseline == "before-last-load":
            assert off.get("/readyz").status_code == 503
        assert _history(pg) == before
    upgrade = tmp_path / "upgrade.toml"
    upgrade.write_text(config.read_text() + "upgrade_dsn_file='loader.dsn'\nupgrade_volume='.'\n")
    settings = resolve(load(upgrade).viewer, tmp_path)
    shape = "viewer_derived.unknown_signal"
    filenode = f"SELECT pg_relation_filenode('{shape}')"
    heap = pg.execute(filenode).fetchone()
    interrupted, retries = _interrupt_each(pg, settings, before, source, tmp_path)
    expected = [("install",), *((retry,) for retry in retries)]
    with TestClient(create_app(settings), "http://localhost") as client:
        assert _settled(client) == "ready"
        assert client.get("/").status_code == 200
        assert client.get("/api/v1/changes").status_code == 200
        edits = "SELECT value FROM viewer.edit WHERE kind='name' ORDER BY value"
        assert pg.execute(edits).fetchall() == sorted(expected)
        after = _history(pg)
        assert len(after) - len(before) == interrupted
        assert set(before) <= set(after)
        if baseline == "before-last-load":
            assert after != before
            assert pg.execute("SELECT last_loaded FROM radio.harvest_job").fetchall() == []
        assert pg.execute(filenode).fetchone() == heap
        assert pg.execute(f"SELECT occupied_hz,line_hz FROM {shape}").fetchall() == []
        _service(tmp_path, source, _old_phase(before, after))
        if after != before:
            assert pg.execute("SELECT count(*) FROM viewer.change_set").fetchone() == (
                len(expected),
            )
        else:
            expected.append(("old",))
        _service(tmp_path, Path("src").resolve(), "current")
        assert _history(pg) == after
        assert pg.execute(edits).fetchall() == sorted([*expected, ("current",)])
        assert client.get("/readyz").status_code == 200
