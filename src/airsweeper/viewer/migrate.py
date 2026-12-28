"""Create and upgrade the viewer's own tables, and the commands that look after them.

A file sql/edit/NNNN_name.sql runs once in the schema "viewer", and sql/derived/NNNN_name.sql in
"viewer_derived". Files run in order of name. Names already recorded are skipped, not only lower
numbers, so files from different branches may arrive in any order.
"""

from __future__ import annotations

from collections.abc import Collection
from pathlib import Path

import psycopg
from psycopg import Connection, sql

from airsweeper.config import ConfigError
from airsweeper.viewer.settings import Settings

SCHEMAS = {"edit": "viewer", "derived": "viewer_derived"}
_FOLDER = Path(__file__).with_name("sql")
_LOCK = 319000401


def lock(conn: Connection) -> None:
    conn.execute("SELECT pg_advisory_xact_lock(%s)", (_LOCK,))


def apply(conn: Connection, group: str, only: Collection[str] | None = None) -> list[str]:
    """Run the files of one group that have not run yet, inside the caller's transaction."""
    schema = SCHEMAS[group]
    files = {path.stem: path for path in sorted((_FOLDER / group).glob("*.sql"))}
    if not files:
        return []
    # IF NOT EXISTS would ask for the right to create schemas even when this one exists.
    if conn.execute("SELECT to_regnamespace(%s)", (schema,)).fetchone() == (None,):
        conn.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
    conn.execute("SELECT set_config('search_path',%s,true)", (f"{schema},public",))
    conn.execute(
        sql.SQL(
            "CREATE TABLE IF NOT EXISTS {}.migration(name text PRIMARY KEY, at timestamptz NOT NULL DEFAULT now())"
        ).format(sql.Identifier(schema))
    )
    done = {name for (name,) in conn.execute("SELECT name FROM migration")}
    fresh = [name for name in files if name not in done and (only is None or name in only)]
    for name in fresh:
        conn.execute(files[name].read_bytes(), prepare=False)
        conn.execute("INSERT INTO migration(name) VALUES(%s)", (name,))
    return fresh


def _let_read(conn: Connection, reader: str) -> None:
    """The pages show edits through the reading connection."""
    for schema in SCHEMAS.values():
        if conn.execute("SELECT to_regnamespace(%s)", (schema,)).fetchone() == (None,):
            continue
        for text in (
            "GRANT USAGE ON SCHEMA {0} TO {1}",
            "GRANT SELECT ON ALL TABLES IN SCHEMA {0} TO {1}",
        ):
            conn.execute(sql.SQL(text).format(sql.Identifier(schema), sql.Identifier(reader)))


def migrate(settings: Settings) -> list[str]:
    """Bring both schemas up to date in one transaction. Return the files that ran."""
    with psycopg.connect(settings.read_dsn, connect_timeout=5) as conn:
        reader = conn.info.user
    with psycopg.connect(settings.edit_dsn, connect_timeout=5) as conn:
        lock(conn)
        ran = [name for group in SCHEMAS for name in apply(conn, group)]
        if reader != conn.info.user:
            _let_read(conn, reader)
    return ran


def command(settings: Settings, action: str, path: Path | None) -> str:
    """Run "airsweeper viewer ACTION". Return what to print."""
    if not settings.edit_dsn:
        raise ConfigError(f"viewer {action} needs edit_dsn_file")
    try:
        return _run(settings, action, path)
    except psycopg.Error as error:
        # The driver's own text can hold host names and values.
        raise ValueError(f"the database did not allow this ({type(error).__name__})") from error


def _run(settings: Settings, action: str, path: Path | None) -> str:
    from airsweeper.viewer.edits import backup

    if action == "migrate":
        ran = migrate(settings)
        return f"added {', '.join(ran)}" if ran else "the viewer's tables are up to date"
    if path is None:
        raise ConfigError(f"viewer {action} needs a {'folder' if action == 'backup' else 'file'}")
    if action == "backup":
        return f"wrote {backup.write(settings.edit_dsn, path)}"
    if action == "import-suggestions":
        from airsweeper.viewer.edits import suggestions

        return suggestions.load(settings.edit_dsn, path)
    rows = backup.restore(settings.edit_dsn, path)
    migrate(settings)
    return f"restored {rows} rows"
