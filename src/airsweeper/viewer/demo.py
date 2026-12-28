"""The demo owns a fresh local PostgreSQL server, never the configured search copy."""

from __future__ import annotations

import json
import os
import secrets
import signal
import subprocess
import time
from collections.abc import Generator
from contextlib import closing, contextmanager
from dataclasses import asdict
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

import psycopg
from psycopg import sql
from psycopg.conninfo import make_conninfo

from airsweeper.catalogue import Catalogue
from airsweeper.config import FileRoot, FileRoots, Viewer
from airsweeper.harvest import replica
from airsweeper.sigmf import meta_path, read_meta
from airsweeper.storage import Folder
from airsweeper.viewer import migrate, serve, settings
from airsweeper.viewer.database_image import database_image
from airsweeper.viewer.import_sweep import import_sweep


def _docker(*args: str, password: str = "") -> str:
    return subprocess.check_output(
        ["docker", *args],
        env={**os.environ, "POSTGRES_PASSWORD": password},
        text=True,
        timeout=60,
        start_new_session=True,
    ).strip()


def _connect(dsn: str) -> psycopg.Connection:
    deadline = time.monotonic() + 45
    while True:
        try:
            return psycopg.connect(dsn, connect_timeout=3, autocommit=True)
        except psycopg.OperationalError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.25)


@contextmanager
def _server() -> Generator[tuple[str, str]]:
    """Only use an installed local image. Remove anonymous volumes on every exit."""
    if password := os.environ.pop("AIRSWEEPER_DEMO_SIDECAR", ""):
        # The image shares only the temporary database's network namespace.
        # Its launcher removes both containers. Never mount the Docker socket.
        yield (
            "",
            make_conninfo(
                host="127.0.0.1",
                port=5432,
                user="postgres",
                dbname="airsweeper_demo",
                password=password,
            ),
        )
        return
    password = secrets.token_hex(24)
    name = f"airsweeper-demo-{uuid4().hex}"
    endpoint = os.environ.get("DOCKER_HOST") or _docker(
        "context", "inspect", "--format", "{{.Endpoints.docker.Host}}"
    )
    if not endpoint.startswith(("unix:", "npipe:")):
        raise ValueError("use local Docker for the demo")
    # Wait for Docker to return ownership before acting on Ctrl+C or a service stop.
    former = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGINT, signal.SIGTERM})
    container = ""
    try:
        container = _docker(
            "run",
            "-d",
            "--pull=never",
            "--name",
            name,
            "-p",
            "127.0.0.1::5432",
            "-e",
            "POSTGRES_PASSWORD",
            "-e",
            "POSTGRES_DB=airsweeper_demo",
            database_image(),
            password=password,
        )
        signal.pthread_sigmask(signal.SIG_SETMASK, former)
        port = int(_docker("port", container, "5432/tcp").rsplit(":", 1)[1])
        yield (
            container,
            make_conninfo(
                host="127.0.0.1",
                port=port,
                user="postgres",
                dbname="airsweeper_demo",
                password=password,
            ),
        )
    finally:
        try:
            if container:
                _docker("rm", "--force", "--volumes", container)
        finally:
            signal.pthread_sigmask(signal.SIG_SETMASK, former)


@contextmanager
def database() -> Generator[tuple[str, str]]:
    """Create just the demo schemas on a new server owned by this run."""
    with _server() as (container, dsn):
        with _connect(dsn) as pg:
            pg.execute("CREATE SCHEMA radio")
            pg.execute("CREATE EXTENSION IF NOT EXISTS vector")
            pg.execute("CREATE EXTENSION IF NOT EXISTS pg_search")
            pg.execute("CREATE EXTENSION IF NOT EXISTS postgis")
            replica.initialise(pg)
        yield container, dsn


def _accounts(pg: psycopg.Connection, dsn: str, base: Path) -> None:
    for role in ("demo_read", "demo_edit"):
        password = secrets.token_hex(24)
        pg.execute(
            sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(
                sql.Identifier(role), sql.Literal(password)
            )
        )
        path = base / role
        path.touch(mode=0o600)
        path.write_text(make_conninfo(dsn, user=role, password=password))
    pg.execute("GRANT CREATE ON DATABASE airsweeper_demo TO demo_edit")
    pg.execute("GRANT USAGE ON SCHEMA radio TO demo_read,demo_edit")
    pg.execute("GRANT SELECT ON ALL TABLES IN SCHEMA radio TO demo_read,demo_edit")


def _recordings(pg: psycopg.Connection, folder: Folder) -> None:
    with closing(Catalogue(folder.catalogue, readonly=True)) as catalogue:
        for row in catalogue.rows("SELECT name FROM recording WHERE state='done' AND synthetic=1"):
            meta = read_meta(meta_path(folder.recordings, row["name"]))
            if not meta.synthetic:
                raise ValueError("not a demo recording")
            pg.execute(
                """INSERT INTO radio.recording(uid,path,radio,stage,start,seconds,centre_hz,rate,setup)
                   VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                (
                    uuid4(),
                    str(folder.recordings / meta.file),
                    meta.radio,
                    meta.pass_name,
                    meta.start,
                    meta.seconds,
                    meta.centre_hz,
                    meta.rate_hz,
                    json.dumps({"capture": asdict(meta)}),
                ),
            )


def show(folder: Folder, port: int) -> None:
    """Publish only this invocation's invented recordings and start the normal viewer."""
    root = str(folder.root.absolute())
    raw = Viewer(
        port=port,
        read_dsn_file="demo_read",
        edit_dsn_file="demo_edit",
        roots=FileRoots(clips=FileRoot(root, root)),
    )
    with database() as (container, dsn), TemporaryDirectory() as directory:
        if container:
            print(f"Demo database: {container[:12]}", flush=True)
        base = Path(directory)
        with psycopg.connect(dsn, connect_timeout=5) as pg:
            _recordings(pg, Folder(Path(root)))
            _accounts(pg, dsn, base)
        resolved = settings.resolve(raw, base)
        migrate.migrate(resolved)
        with psycopg.connect(resolved.edit_dsn, connect_timeout=5) as edit:
            import_sweep(edit, folder)
        print(f"Open the invented sweep at http://127.0.0.1:{port}/#/sweep", flush=True)
        serve(raw, base)
