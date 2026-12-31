"""The real database and the real command, for tests, browser checks and timing runs."""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
from collections.abc import Generator
from contextlib import contextmanager, nullcontext
from pathlib import Path
from urllib.error import URLError
from urllib.request import urlopen

import psycopg
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from airsweeper.viewer.database_image import database_image

READER = "viewer_read"


def docker(*args: str, timeout: float = 120) -> str:
    # Let viewer-dev collect the container ID and remove its volumes even on Ctrl+C.
    return subprocess.check_output(
        ["docker", *args], timeout=timeout, text=True, start_new_session=True
    ).strip()


def connect(dsn: str, seconds: float = 60) -> psycopg.Connection:
    """Wait for a database that is starting."""
    end = time.monotonic() + seconds
    while True:
        try:
            return psycopg.connect(dsn, connect_timeout=3, autocommit=True)
        except psycopg.OperationalError:
            if time.monotonic() > end:
                raise
            time.sleep(0.3)


@contextmanager
def paradedb(*options: str, settings: tuple[str, ...] = ()) -> Generator[tuple[str, str]]:
    """A disposable database with an empty "radio" schema: its container and connection string.

    "options" go to docker run and "settings" to the PostgreSQL server.
    """
    port = "127.0.0.1::5432"
    trust = ("-e", "POSTGRES_HOST_AUTH_METHOD=trust")
    container = docker("run", "-d", *trust, "-p", port, *options, database_image(), *settings)
    try:
        address = docker("port", container, "5432/tcp").split(":")[-1]
        dsn = f"host=127.0.0.1 port={address} user=postgres dbname=postgres"
        with connect(dsn) as pg:
            for name in ("vector", "pg_search", "postgis"):
                pg.execute(f"CREATE EXTENSION IF NOT EXISTS {name}")
            pg.execute("CREATE SCHEMA radio")
        yield container, dsn
    finally:
        docker("rm", "--force", "--volumes", container)


def as_reader(dsn: str) -> str:
    return make_conninfo(dsn, user=READER)


def reader(pg: psycopg.Connection, dsn: str) -> str:
    """Let a user that can only read the search copy in, as the setup guide says."""
    pg.execute(f"CREATE ROLE {READER} LOGIN")
    pg.execute(f"GRANT USAGE ON SCHEMA radio TO {READER}")
    pg.execute(f"GRANT SELECT ON ALL TABLES IN SCHEMA radio TO {READER}")
    return as_reader(dsn)


@contextmanager
def copy(dsn: str, name: str) -> Generator[str]:
    """A private copy of a filled database, for something that may change it."""
    source = str(conninfo_to_dict(dsn)["dbname"])
    with connect(make_conninfo(dsn, dbname="template1")) as pg:
        for attempt in range(50):
            try:
                # A search extension's own worker may still hold the source open.
                pg.execute(
                    "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname=%s",
                    (source,),
                )
                pg.execute(
                    sql.SQL("CREATE DATABASE {} TEMPLATE {}").format(
                        sql.Identifier(name), sql.Identifier(source)
                    )
                )
                break
            except psycopg.errors.ObjectInUse:
                if attempt == 49:
                    raise
                time.sleep(0.1)
        try:
            yield make_conninfo(dsn, dbname=name)
        finally:
            pg.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(name)))


def _ready(url: str, process: subprocess.Popen) -> None:
    end = time.monotonic() + 30
    while True:
        try:
            with urlopen(url + "readyz", timeout=5) as reply:
                assert json.load(reply), "the viewer sent an empty answer"
                if process.poll() is not None:
                    raise RuntimeError("another program answers on the viewer's port")
                return
        except (URLError, ConnectionError, TimeoutError) as error:
            if process.poll() is not None or time.monotonic() > end:
                raise RuntimeError("the viewer did not become ready") from error
            time.sleep(0.1)


def _tail(path: Path, limit: int = 4000) -> str:
    try:
        text = path.read_text(errors="replace").strip()
    except OSError:
        return ""
    return f"viewer log ({path.name}):\n{text[-limit:]}" if text else ""


@contextmanager
def viewer(
    folder: Path,
    dsn: str,
    more: str = "",
    *,
    edit: str | None = None,
    copies: Path | None = None,
    listener: socket.socket | None = None,
    env: dict[str, str] | None = None,
) -> Generator[str]:
    """Run "airsweeper viewer" on a free port, with "more" settings. Gives its address, with a slash.

    With "edit", a connection string that may write, migrate before starting the viewer
    and its worker. A browser check cannot prepare tables until the viewer is ready.
    For a restart, the caller keeps the same loopback listener open across both runs.
    """
    secret = folder / "read.dsn"
    secret.write_text(dsn)
    secret.chmod(0o600)
    config = folder / "viewer.toml"
    text = "read_dsn_file = 'read.dsn'\n"
    if edit:
        other = folder / "edit.dsn"
        other.write_text(edit)
        other.chmod(0o600)
        text += "edit_dsn_file = 'edit.dsn'\n"
    if copies:
        text += f"copies = '{copies}'\n"
    environment = {k: v for k, v in os.environ.items() if not k.startswith("AIRSWEEPER_")}
    environment.update(env or {})
    options = ["--config", str(config)]
    log_path = folder / "viewer.log"
    # Reserve the port through migration and exec. Unless restarting, let Uvicorn
    # start listening so readiness probes fail promptly if the command exits.
    with socket.socket() if listener is None else nullcontext(listener) as bound:
        if listener is None:
            bound.bind(("127.0.0.1", 0))
        port = bound.getsockname()[1]
        config.write_text(f"[viewer]\nport = {port}\n" + text + more)
        if edit:
            subprocess.run(
                [sys.executable, "-m", "airsweeper.cli", "viewer", "migrate", *options],
                env=environment,
                stdout=subprocess.DEVNULL,
                check=True,
                timeout=60,
            )
        fd = bound.fileno()
        launcher = Path(__file__).with_name("bound_viewer.py")
        with log_path.open("wb") as log:
            process = subprocess.Popen(
                [sys.executable, str(launcher), str(fd), *options],
                pass_fds=(fd,),
                env=environment,
                stdout=log,
                stderr=subprocess.STDOUT,
            )
    failed: BaseException | None = None
    try:
        url = f"http://127.0.0.1:{port}/"
        _ready(url, process)
        yield url
    except BaseException as error:
        failed = error
        raise
    finally:
        process.terminate()
        try:
            process.wait(10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
        if failed is not None and (note := _tail(log_path)):
            failed.add_note(note)
