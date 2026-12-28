"""Local SQLite snapshots for the optional browser feed, not PostgreSQL publication."""

from pathlib import Path

from .winners import sources

__all__ = ["local_id", "project", "schema_name", "sources"]


def schema_name(index):
    """Name an attachment consistently across events, transcripts and coverage."""
    return f"extra{index}" if index else "main"


def local_id(column, index, count):
    """Keep the first store's positive keys and interleave the rest below zero."""
    return f"-(({column}-1)*{count - 1}+{index})" if index else column


def project(db, sources):
    """Union selected events only, remapping each database's local integer keys."""
    rid = int(sources[0][1])
    for table, column in (("recordings", "id"), ("observations", "recording")):
        db.execute(f"CREATE TEMP VIEW {table} AS SELECT * FROM main.{table} WHERE {column}={rid}")
    pieces = {table: [] for table in ("calls", "messages", "positions", "runs")}
    for index, (path, recording, readers, folder) in enumerate(sources):
        schema = schema_name(index)
        if index:
            db.execute(f"ATTACH DATABASE ? AS {schema}", (path.as_uri() + "?immutable=1",))
            if (
                db.execute(f"SELECT uid FROM {schema}.recording_identity").fetchone()
                != db.execute(
                    "SELECT uid FROM main.recording_identity WHERE recording=?", (rid,)
                ).fetchone()
            ):
                raise ValueError("recording identity changed")
        db.create_function(f"selected{index}", 1, set(readers).__contains__)

        def audio(name, directory=folder):
            return str(directory / "audio" / Path(name).name) if name else None

        db.create_function(f"audio{index}", 1, audio)
        for table, queries in pieces.items():
            columns = [r[1] for r in db.execute(f"PRAGMA {schema}.table_xinfo({table})")]
            values = []
            for col in columns:
                expr = col
                if col == "recording":
                    expr = str(rid)
                elif col == "mp3":
                    expr = f"CASE WHEN encrypted=1 THEN NULL ELSE audio{index}(mp3) END"
                elif index and col in {"id", "run", "message", "call"}:
                    expr = local_id(col, index, len(sources))
                values.append(f'({expr}) AS "{col}"')
            query = f"SELECT {','.join(values)} FROM {schema}.{table}"
            if table in ("calls", "messages"):
                query += f" WHERE recording={int(recording)}"
                if len(sources) > 1:
                    query += f" AND selected{index}(decoder)"
            queries.append(query)
    for table, queries in pieces.items():
        db.execute(f"CREATE TEMP VIEW {table} AS " + " UNION ALL ".join(queries))
