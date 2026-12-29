"""Index an offline Artemis 4.2 database folder without copying any media."""

import argparse
import math
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

import psycopg
from psycopg.types.json import Jsonb

from airsweeper import config
from airsweeper.viewer.settings import Root, resolve

# Artemis' documents table names media by numeric document ID, not the display name.
_PREVIEWS = {"Image": ("long", {"png"}), "Audio": ("audio", {"wav", "mp3", "ogg"})}
_FIELDS = {
    "frequency": "Frequency (Hz)",
    "bandwidth": "Bandwidth (Hz)",
    "acf": "Autocorrelation period (ms)",
    "modulation": "Modulation",
}


def _label(value: object) -> str:
    if (
        not isinstance(value, str)
        or not value.strip()
        or not value.isprintable()
        or len(value) > 300
    ):
        raise ValueError("invalid label")
    return value.strip()


def _number(value: object) -> int:
    if type(value) is not int or value < 1:
        raise ValueError("invalid identifier or frequency")
    return value


def _measurements(db: sqlite3.Connection) -> dict[int, dict[str, list]]:
    records: dict[int, dict[str, list]] = {}
    for field in _FIELDS:
        # Only the four fixed table names above can reach this statement.
        sql = f"SELECT sig_id,value FROM {field} WHERE value IS NOT NULL ORDER BY sig_id,value"
        for key, value in db.execute(sql):
            if field == "modulation":
                value = _label(value)
            elif field == "acf":
                if type(value) not in (float, int) or not math.isfinite(value) or value <= 0:
                    raise ValueError("invalid autocorrelation period")
            else:
                value = _number(value)
            values = records.setdefault(_number(key), {}).setdefault(field, [])
            if not values or values[-1] != value:
                values.append(value)
    return records


def _previews(db: sqlite3.Connection, folder: Path) -> dict[int, dict[str, str]]:
    media = folder / "media"
    found: dict[int, dict[str, str]] = {}
    for key, doc, kind, ext in db.execute(
        "SELECT sig_id,doc_id,type,extension FROM documents WHERE preview=1 ORDER BY doc_id"
    ):
        if kind not in _PREVIEWS:
            continue
        role, allowed = _PREVIEWS[kind]
        if ext not in allowed:
            continue
        name = f"{_number(doc)}.{ext}"
        path = media / name
        if media.is_symlink() or path.is_symlink() or not path.is_file():
            raise ValueError("missing or indirect preview")
        found.setdefault(_number(key), {}).setdefault(role, name)
    return found


def import_artemis(pg: psycopg.Connection, folder: Path, source: str, root: Root) -> int:
    """Register a new immutable source in one transaction. Reject partial imports."""
    source = _label(source)
    folder = folder.resolve(strict=True)
    relative = folder.relative_to(root.folder.resolve(strict=True))
    if source == "Type guide" or not folder.is_dir():
        raise ValueError("choose an examples folder and a new catalogue name")
    db_file = folder / "data.sqlite"
    if db_file.is_symlink() or not db_file.is_file():
        raise ValueError("expected data.sqlite")
    if any((folder / f"data.sqlite-{suffix}").exists() for suffix in ("wal", "journal")):
        raise ValueError("close the database before importing")
    prefix = "/".join((root.prefix.rstrip("/"), *relative.parts, "media"))
    with (
        closing(sqlite3.connect(db_file.as_uri() + "?mode=ro&immutable=1", uri=True)) as db,
        pg.transaction(),
    ):
        db.execute("PRAGMA trusted_schema=OFF")
        db.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 4 << 20)
        facts = _measurements(db)
        files = _previews(db, folder)
        pg.execute("LOCK TABLE viewer.catalogue_entry IN SHARE ROW EXCLUSIVE MODE")
        if pg.execute(
            "SELECT 1 FROM viewer.catalogue_entry WHERE source=%s LIMIT 1", (source,)
        ).fetchone():
            raise ValueError("catalogue name already used")
        count = 0
        for key, name in db.execute("SELECT sig_id,name FROM signals ORDER BY sig_id"):
            # Use the same read-only identity convention as the other reference snapshots.
            slug = f"reference:artemis:{source}:{_number(key)}"
            entry = uuid5(NAMESPACE_URL, slug)
            values = facts.pop(key, {})
            media = files.pop(key, {})
            ids: dict[str, UUID] = {role: uuid4() for role in media}
            detail: dict[str, Any] = {
                "name": _label(name),
                "count": 0,
                "description": "Local Artemis reference",
                "artemis": values,
                "measurements": {
                    _FIELDS[k]: ", ".join(map(str, readings)) for k, readings in values.items()
                },
                "examples": [{"files": {k: str(v) for k, v in ids.items()}}] if ids else [],
            }
            pg.execute(
                "INSERT INTO viewer.catalogue_entry(id,source,slug,detail) VALUES(%s,%s,%s,%s)",
                (entry, source, slug, Jsonb(detail)),
            )
            for role, file_id in ids.items():
                pg.execute(
                    "INSERT INTO viewer.catalogue_file(id,entry,location,stem) VALUES(%s,%s,%s,%s)",
                    (file_id, entry, f"{prefix}/{media[role]}", file_id),
                )
            count += 1
        if not count or files or facts:
            raise ValueError("empty or inconsistent catalogue")
    return count


def main(argv: list[str] | None = None) -> int:
    """Use only the configured edit connection and local examples root."""
    parser = argparse.ArgumentParser(prog="airsweeper viewer import-artemis", description=__doc__)
    parser.add_argument("folder", type=Path)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--source", required=True, help="unused name for this edition")
    args = parser.parse_args(argv)
    try:
        settings = resolve(config.load(args.config).viewer, args.config.parent)
        root = settings.roots.get("examples")
        if not root or not settings.edit_dsn:
            parser.error("set viewer.edit_dsn_file and viewer.roots.examples first")
        with psycopg.connect(settings.edit_dsn, connect_timeout=5) as pg:
            count = import_artemis(pg, args.folder, args.source, root)
    except (psycopg.Error, sqlite3.Error, OSError, ValueError, OverflowError) as error:
        parser.exit(
            1,
            f"Artemis import failed ({type(error).__name__}). Check the local snapshot, previews, new source name and migrated viewer.\n",
        )
    print(f"Indexed {count} Artemis entries.")
    return 0
