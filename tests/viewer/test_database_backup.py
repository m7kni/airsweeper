"""Restore the public backup command's archive with the disposable server's clients."""

import os
import shlex
import shutil
import subprocess
import sys

import pytest
from psycopg import sql
from psycopg.conninfo import make_conninfo

from tests.viewer.data import servers


@pytest.mark.skipif(os.getenv("TEST_PARADEDB") != "1", reason="needs the disposable ParadeDB image")
def test_full_backup_roundtrip(tmp_path, monkeypatch):
    service = tmp_path / "service.conf"
    service.write_text("[airsweeper-backup]\nhost=127.0.0.1\nuser=postgres\ndbname=backup_source\n")
    service.chmod(0o600)
    folder = tmp_path / "archives"
    tools = tmp_path / "tools"
    tools.mkdir()
    docker = shutil.which("docker")
    assert docker is not None
    tables = {
        "radio.search_copy": 3,
        "control.work_queue": 2,
        "viewer.notes": 1,
        "viewer_derived.transcripts": 4,
    }
    mount = "/tmp/airsweeper-backup.conf"
    with servers.paradedb("-v", f"{service}:{mount}:ro") as (container, dsn):
        # The image installs pg_cron in its default database. Keep that
        # database out of the round trip between two disposable user databases.
        with servers.connect(dsn) as admin:
            admin.execute("CREATE DATABASE backup_source TEMPLATE template0")
            admin.execute("CREATE DATABASE restored TEMPLATE template0")
        with servers.connect(make_conninfo(dsn, dbname="backup_source")) as source:
            source.execute("CREATE EXTENSION vector")
            for schema in ("radio", "control", "viewer", "viewer_derived"):
                source.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
            for name, count in tables.items():
                table = sql.Identifier(*name.split("."))
                source.execute(sql.SQL("CREATE TABLE {} (id integer PRIMARY KEY)").format(table))
                source.execute(
                    sql.SQL("INSERT INTO {} SELECT s FROM generate_series(1, %s) s").format(table),
                    (count,),
                )
        # Use the matched clients in the pinned database image even when no
        # PostgreSQL client is installed on the test runner.
        for name in ("pg_dump", "pg_restore"):
            wrapper = tools / name
            command = [
                docker,
                "exec",
                "-i",
                "--user=0",
                "-e",
                "PGSERVICE",
                "-e",
                f"PGSERVICEFILE={mount}",
            ]
            wrapper.write_text(f'#!/bin/sh\nexec {shlex.join([*command, container, name])} "$@"\n')
            wrapper.chmod(0o700)
        monkeypatch.setenv("OTEL_SDK_DISABLED", "true")
        monkeypatch.setenv("PATH", f"{tools}{os.pathsep}{os.environ.get('PATH', '')}")
        run = subprocess.run(
            [
                sys.executable,
                "-m",
                "airsweeper.viewer.backup",
                str(folder),
                "--service-file",
                str(service),
            ],
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )
        assert run.returncode == 0, run.stderr
        (archive,) = folder.glob("airsweeper-db-*.dump")
        with archive.open("rb") as stream:
            subprocess.run(
                [
                    docker,
                    "exec",
                    "-i",
                    container,
                    "pg_restore",
                    "--exit-on-error",
                    "--host=127.0.0.1",
                    "--username=postgres",
                    "--dbname=restored",
                ],
                stdin=stream,
                timeout=60,
                check=True,
            )
        with servers.connect(make_conninfo(dsn, dbname="restored")) as restored:
            assert restored.execute(
                "SELECT extname FROM pg_extension WHERE extname='vector'"
            ).fetchone() == ("vector",)
            for name, count in tables.items():
                rows = restored.execute(
                    sql.SQL("SELECT id FROM {} ORDER BY id").format(
                        sql.Identifier(*name.split("."))
                    )
                ).fetchall()
                assert rows == [(i,) for i in range(1, count + 1)], name
