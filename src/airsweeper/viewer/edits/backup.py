"""Copy the edit schema to one file, and back into an empty database.

The file is a zip of PostgreSQL COPY texts and a list of the tables, so it needs no other program
and does not depend on the version of the server.
"""

from __future__ import annotations

import json
import os
import zipfile
from collections.abc import Generator
from contextlib import contextmanager
from datetime import UTC, datetime
from graphlib import TopologicalSorter
from pathlib import Path

import psycopg
from psycopg import Connection, IsolationLevel, sql

from airsweeper.viewer import migrate
from airsweeper.viewer.edits import store

_FORMAT = 1
_CHUNK = 1 << 20


@contextmanager
def _connect(dsn: str, *, read_only: bool = False) -> Generator[Connection]:
    with psycopg.connect(dsn, connect_timeout=5, client_encoding="utf8") as conn:
        if read_only:
            conn.read_only = True
            conn.isolation_level = IsolationLevel.REPEATABLE_READ
        conn.execute("SET LOCAL timezone='UTC'")
        conn.execute("SET LOCAL datestyle='ISO'")
        yield conn


def _tables(conn: Connection) -> dict[str, list[str]]:
    """The tables and their stored columns, each table after those that it refers to."""
    columns: dict[str, list[str]] = {}
    for table, column in conn.execute(
        """SELECT c.relname,a.attname FROM pg_class c JOIN pg_attribute a ON a.attrelid=c.oid
        WHERE c.relnamespace='viewer'::regnamespace AND c.relkind='r' AND a.attnum>0
            AND NOT a.attisdropped AND a.attgenerated='' AND c.relname<>'migration'
        ORDER BY c.relname,a.attnum"""
    ):
        columns.setdefault(table, []).append(column)
    order: TopologicalSorter[str] = TopologicalSorter(dict.fromkeys(columns, ()))
    for table, needs in conn.execute(
        """SELECT DISTINCT a.relname,b.relname FROM pg_constraint k JOIN pg_class a ON a.oid=k.conrelid
        JOIN pg_class b ON b.oid=k.confrelid
        WHERE k.contype='f' AND k.connamespace='viewer'::regnamespace AND a.oid<>b.oid"""
    ):
        order.add(table, needs)
    return {table: columns[table] for table in order.static_order()}


def _copy(table: str, columns: list[str], direction: str) -> sql.Composed:
    names = sql.SQL(",").join(map(sql.Identifier, columns))
    text = "COPY viewer.{}({}) TO STDOUT" if direction == "out" else "COPY viewer.{}({}) FROM STDIN"
    return sql.SQL(text).format(sql.Identifier(table), names)


def write(dsn: str, folder: Path) -> Path:
    """Write one dated file. It gets its name only when it is complete and readable."""
    target = folder / f"viewer-{datetime.now(UTC):%Y%m%dT%H%M%S%fZ}.zip"
    partial = folder / f".{target.name}.partial"
    try:
        with (
            os.fdopen(os.open(partial, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600), "w+b") as file,
            _connect(dsn, read_only=True) as conn,
        ):
            with zipfile.ZipFile(file, "w", zipfile.ZIP_DEFLATED) as bundle:
                tables = []
                for table, columns in _tables(conn).items():
                    if table == "idempotency":
                        continue
                    with (
                        conn.cursor() as cursor,
                        bundle.open(f"{table}.copy", "w", force_zip64=True) as out,
                    ):
                        with cursor.copy(_copy(table, columns, "out")) as rows:
                            for data in rows:
                                out.write(data)
                        tables.append({"name": table, "columns": columns, "rows": cursor.rowcount})
                names = [row[0] for row in conn.execute("SELECT name FROM viewer.migration")]
                about = {"format": _FORMAT, "migrations": sorted(names), "tables": tables}
                bundle.writestr("backup.json", json.dumps(about, indent=1))
            file.flush()
            os.fsync(file.fileno())
            with zipfile.ZipFile(file) as bundle:
                if bundle.testzip():
                    raise OSError("the backup cannot be read back")
        partial.rename(target)
    finally:
        partial.unlink(missing_ok=True)
    return target


def restore(dsn: str, path: Path, *, reader: str | None = None) -> int:
    """Fill a database that has no edits yet. Either everything is restored or nothing."""
    try:
        bundle = zipfile.ZipFile(path)
        about = json.loads(bundle.read("backup.json"))
    except (zipfile.BadZipFile, KeyError) as error:
        raise ValueError("this file is not a backup of the viewer") from error
    if about["format"] != _FORMAT:
        raise ValueError("this backup has another format")
    with bundle, _connect(dsn) as conn:
        migrate.lock(conn)
        conn.execute("SELECT pg_advisory_xact_lock(%s)", (store._LOCK,))
        # Load the rows in their original layout before running any later migrations.
        migrate.apply(conn, "edit", about["migrations"])
        now = {name for (name,) in conn.execute("SELECT name FROM viewer.migration")}
        if not now >= set(about["migrations"]):
            raise ValueError("this backup was made by a newer version of airsweeper")
        for table in _tables(conn):
            found = conn.execute(
                sql.SQL("SELECT EXISTS(SELECT FROM viewer.{})").format(sql.Identifier(table))
            ).fetchone()
            if found == (True,):
                raise ValueError("this database already has edits, so nothing was restored")
        total = 0
        for table in about["tables"]:
            if table["name"] == "idempotency":  # Older archives included cached replies.
                continue
            with conn.cursor() as cursor, bundle.open(f"{table['name']}.copy") as source:
                with cursor.copy(_copy(table["name"], table["columns"], "in")) as rows:
                    while data := source.read(_CHUNK):
                        rows.write(data)
                if cursor.rowcount != table["rows"]:
                    raise ValueError("this backup is damaged, so nothing was restored")
            total += table["rows"]
            _continue_numbers(conn, table["name"], table["columns"])
        conn.execute(
            """UPDATE viewer.job SET state='failed',finished=now(),
            error='It was not finished when the backup was made.' WHERE state IN ('waiting','running')"""
        )
        migrate.finish(conn, reader or conn.info.user)
    return total


def _continue_numbers(conn: Connection, table: str, columns: list[str]) -> None:
    """COPY keeps row numbers but does not move the counter behind them."""
    for column in columns:
        row = conn.execute(
            "SELECT pg_get_serial_sequence(format('viewer.%%I',%s::text),%s)", (table, column)
        ).fetchone()
        if row and row[0]:
            names = sql.Identifier(table), sql.Identifier(column)
            largest = conn.execute(
                sql.SQL("SELECT max({1}) FROM viewer.{0}").format(*names)
            ).fetchone()
            if largest and largest[0] is not None:
                # Unlike setval, restarting an identity rolls back with the restored rows.
                conn.execute(
                    sql.SQL("ALTER TABLE viewer.{} ALTER COLUMN {} RESTART WITH {}").format(
                        *names, sql.Literal(largest[0] + 1)
                    )
                )
