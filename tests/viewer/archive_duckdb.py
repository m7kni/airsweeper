"""Optional second database: read an explicitly detached synthetic export."""

import json
import os
from pathlib import Path

from airsweeper import cli
from tests.viewer.data import servers
from tests.viewer.test_archive import populate

pytest_plugins = ["tests.test_listen_search"]

# Upstream pg_duckdb release image, never installed on the primary.
_IMAGE = "pgduckdb/pgduckdb:18-v1.2.3@sha256:515797cd8728efa5fb5a291aaec3a4e8ceaf225923479c5563c2dbf121f6fa09"


def test_archive_counts(postgres, tmp_path, capsys):
    pg, dsn = postgres
    populate(pg, tmp_path)
    expected = {}
    for table in ("frame", "burst"):
        rows = pg.execute(
            f"SELECT recording_id,decoder_id,count(*) FROM radio.{table} GROUP BY 1,2 ORDER BY 1,2"
        ).fetchall()
        assert len(rows) >= 2
        expected[table] = [list(row) for row in rows]
    capsys.readouterr()
    assert (
        cli.main(
            [
                "archive",
                "detach-partitions",
                "--dsn-file",
                str(dsn),
                "--directory",
                str(tmp_path),
                "--before",
                "2025-02-01",
                "--detach",
            ]
        )
        == 0
    )
    folder = Path(capsys.readouterr().out.strip())
    assert pg.execute(
        "SELECT (SELECT count(*) FROM radio.frame),(SELECT count(*) FROM radio.burst)"
    ).fetchone() == (0, 0)
    container = servers.docker(
        "run",
        "-d",
        "--user",
        f"{os.getuid()}:{os.getgid()}",
        "-e",
        "POSTGRES_HOST_AUTH_METHOD=trust",
        "-e",
        "PGDATA=/tmp/analytics",
        "--mount",
        f"type=bind,src={folder},dst=/archive,readonly",
        "-p",
        "127.0.0.1::5432",
        _IMAGE,
    )
    try:
        port = servers.docker("port", container, "5432/tcp").split(":")[-1]
        address = f"host=127.0.0.1 port={port} user=postgres dbname=postgres"
        other = tmp_path / "analytics.dsn"
        other.write_text(address)
        other.chmod(0o600)
        with servers.connect(address) as analytics:
            analytics.execute("CREATE EXTENSION IF NOT EXISTS pg_duckdb")
            analytics.execute("ALTER DATABASE postgres SET default_transaction_read_only=on")
        assert (
            cli.main(["archive", "counts", "--dsn-file", str(other), "--directory", "/archive"])
            == 0
        )
        assert json.loads(capsys.readouterr().out) == expected
    finally:
        servers.docker("rm", "--force", "--volumes", container)
