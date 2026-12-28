"""Build the viewer's search indexes online and refresh planner statistics."""

from pathlib import Path

import psycopg
from psycopg import sql

from airsweeper.config import ConfigError
from airsweeper.listen_search import private


def _indexes(pg: psycopg.Connection) -> None:
    # On monthly replicas event is a union view. Only hot_event holds calls
    # and messages. The recording lookup in 0099 does not cover their IDs.
    row = pg.execute("SELECT relkind FROM pg_class WHERE oid='radio.event'::regclass").fetchone()
    event = "hot_event" if row == ("v",) else "event"
    pg.execute(
        sql.SQL("""CREATE INDEX CONCURRENTLY IF NOT EXISTS event_words
            ON radio.{} (recording_id, id) WHERE kind IN ('call','message')""").format(
            sql.Identifier(event)
        )
    )
    indexes = [("radio.event_words", f"radio.{event}")]
    if pg.execute("SELECT to_regclass('radio.reading_minute') IS NOT NULL").fetchone() == (True,):
        pg.execute("""CREATE INDEX CONCURRENTLY IF NOT EXISTS reading_searched
            ON radio.reading_minute (recording_id, decoder_id, minute) INCLUDE (state)
            WHERE state IN ('empty','found')""")
        indexes.append(("radio.reading_searched", "radio.reading_minute"))
    # A cancelled concurrent build can leave an invalid index that IF NOT EXISTS skips.
    for index, table in indexes:
        valid = pg.execute(
            """SELECT indisvalid FROM pg_index WHERE indexrelid=to_regclass(%s)
                AND indrelid=to_regclass(%s)""",
            (index, table),
        ).fetchone()
        if valid != (True,):
            raise ValueError(f"check {index}: expected a valid index on {table}")


def _analyse(pg: psycopg.Connection) -> int:
    # PostgreSQL can skip a table with just a warning when privileges are missing.
    warnings: list[str] = []
    pg.execute("SET client_min_messages = warning")
    pg.add_notice_handler(lambda notice: warnings.append(notice.severity_nonlocalized or ""))
    # ANALYZE on a partitioned parent already visits each month.
    tables = pg.execute("""SELECT nspname, relname FROM pg_class c
        JOIN pg_namespace n ON n.oid=c.relnamespace
        WHERE nspname IN ('radio','viewer_derived') AND relkind IN ('r','p')
            AND NOT relispartition""").fetchall()
    for schema, table in tables:
        pg.execute(sql.SQL("ANALYZE {}").format(sql.Identifier(schema, table)))
        if "WARNING" in warnings:
            raise ValueError("ANALYZE returned a warning: check maintenance permissions")
    return len(tables)


def command(path: Path | None) -> str:
    """Use a separate private connection file, never the serving roles."""
    if path is None or not (dsn := private(path)):
        raise ConfigError("viewer maintain needs a non-empty private DSN file")
    try:
        # CREATE INDEX CONCURRENTLY cannot run in a transaction block.
        with psycopg.connect(dsn, autocommit=True, connect_timeout=5) as pg:
            pg.execute("SET search_path = pg_catalog")
            _indexes(pg)
            return f"search indexes ready, analysed {_analyse(pg)} top-level tables"
    except KeyboardInterrupt as error:
        raise ValueError("viewer maintenance interrupted: check for invalid indexes") from error
    except psycopg.Error as error:
        raise ValueError(f"viewer maintenance failed ({type(error).__name__})") from error
