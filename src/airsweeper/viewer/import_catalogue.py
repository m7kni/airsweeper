"""Publish one named snapshot of a personal collection to the viewer."""

import argparse
import hashlib
import json
import shutil
import sqlite3
import tempfile
from contextlib import ExitStack, closing
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import psycopg
from psycopg.types.json import Jsonb

from airsweeper import config
from airsweeper.viewer.settings import Root, resolve
from airsweeper.web.collection import LEVELS, safe_slug
from airsweeper.web.gallery import MEASUREMENTS, ROLES, WARNINGS, display_number, display_time

_ENTRIES = """WITH totals AS (
    SELECT slug,min(first) AS first,max(last) AS last,sum(count) AS n,
           min(hz) AS low,max(hz) AS high,max(quality) AS strength
    FROM sightings GROUP BY slug)
    SELECT e.*,t.first,t.last,t.n,t.low,t.high,t.strength FROM entries e
    JOIN totals t USING(slug) WHERE e.target IS NULL ORDER BY e.slug"""

_EXAMPLES = """SELECT e.*,w.silent FROM examples e LEFT JOIN withheld w ON w.id=e.id
    WHERE e.slug=? AND coalesce(w.hidden,0)=0 ORDER BY pinned DESC,quality DESC,e.id"""


def _object(text: str) -> dict[str, Any]:
    value = json.loads(text)
    if not isinstance(value, dict):
        raise TypeError("expected a collection object")
    return value


def _files(
    db: sqlite3.Connection, folder: Path, example: sqlite3.Row, preview: str | None
) -> tuple[dict[str, str], list[tuple[UUID, str, UUID]], bool]:
    generated = False
    files = {}
    registrations = []
    stems: dict[str, UUID] = {}
    for role, ext, digest, data in db.execute(
        "SELECT role,extension,digest,data FROM media WHERE example=?", (example["id"],)
    ):
        if role == "audio" and example["silent"]:
            continue
        expected = ".sigmf-meta" if role in ("iqmeta", "clipmeta") else ROLES.get(role)
        if not expected or (ext != expected and (role, ext) != ("audio", ".wav")):
            raise ValueError("invalid media type")
        if hashlib.sha256(data).hexdigest() != digest:
            raise ValueError("damaged media")
        key = uuid4()
        stem = stems.setdefault(role.removesuffix("meta"), uuid4())
        name = key.hex + ext
        with (folder / name).open("xb") as out:
            out.write(data)
        files[role] = str(key)
        registrations.append((key, name, stem))
        if role == "audio" and digest == preview:
            generated = True
    for role in ("iq", "clip"):
        if (role in files) != (role + "meta" in files):
            raise ValueError("incomplete SigMF pair")
    return files, registrations, generated


def _detail(db: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
    slug = safe_slug(row["slug"])
    best = db.execute(
        """SELECT certainty,measurements FROM sightings WHERE slug=?
        ORDER BY certainty DESC,quality DESC,id LIMIT 1""",
        (slug,),
    ).fetchone()
    facts = {}
    for key, value in _object(best["measurements"]).items():
        if value is None or value == "":
            continue
        # Match the gallery's measurement text without importing its HTML.
        label, unit, scale = MEASUREMENTS.get(key, (key.replace("_", " "), "", 1))
        if isinstance(value, bool):
            value = "Yes" if value else "No"
        elif isinstance(value, int | float):
            value = (
                "<0.001%"
                if key == "clip" and 0 < value < 0.00001
                else display_number(value * scale) + unit
            )
        elif key == "waveform" and isinstance(value, list):
            value = ", ".join(str(shape).replace("_", " ") for shape in value)
        facts[label] = str(value)
    warnings = []
    if row["n"] > 1:
        # These are counts of sightings, not their payloads or summed repeat counts.
        keys = ",".join("?" for _ in WARNINGS)
        totals = dict(
            db.execute(
                f"""SELECT j.key,count(*) FROM sightings s, json_each(s.measurements) j
                    WHERE s.slug=? AND s.source IN ('Survey','Sensitive scan')
                    AND j.key IN ({keys}) AND j.value != 0 GROUP BY j.key""",
                (slug, *WARNINGS),
            )
        )
        warnings = [
            {"label": label, "count": totals[k]} for k, label in WARNINGS.items() if k in totals
        ]
    methods = db.execute(
        """SELECT DISTINCT source,certainty,method FROM sightings WHERE slug=?
        ORDER BY certainty DESC,source,method""",
        (slug,),
    )
    frequencies = [f"{hz / 1e6:.6f}" for hz in (row["low"], row["high"]) if hz]
    return {
        "name": row["corrected"] or row["name"],
        "keywords": row["name"],
        "description": row["note"] or "",
        "category": row["category"] or "signal",
        "bands": row["band"].split(", ") if row["band"] else [],
        "where": " to ".join(dict.fromkeys(frequencies)) + " MHz" if frequencies else "",
        "count": row["n"],
        "first": row["first"],
        "last": row["last"],
        "strength": row["strength"],
        "certainty": LEVELS[best["certainty"]],
        "methods": [" · ".join(filter(None, (s, LEVELS[c], m))) for s, c, m in methods],
        "measurements": facts,
        **({"warnings": warnings} if warnings else {}),
        "examples": [],
    }


def _publish(
    db: sqlite3.Connection, pg: psycopg.Connection, source: str, folder: Path, prefix: str
) -> int:
    count = 0
    for row in db.execute(_ENTRIES):
        entry = uuid4()
        detail = _detail(db, row)
        registrations = []
        for example in db.execute(_EXAMPLES, (row["slug"],)):
            info = _object(example["details"])
            files, added, generated = _files(db, folder, example, info.get("_preview"))
            registrations.extend(added)
            caption = []
            if info.get("start"):
                caption.append(display_time(info["start"]))
            if info.get("snr") is not None:
                caption.append(f"{display_number(info['snr'])} dB")
            if generated:
                caption.append("Generated audio preview")
            detail["examples"].append(
                {
                    "files": files,
                    "hz": round(float(info["f"]) * 1e6) if info.get("f") else None,
                    "pinned": bool(example["pinned"]),
                    "caption": " · ".join(caption),
                }
            )
        pg.execute(
            "INSERT INTO viewer.catalogue_entry(id,source,slug,detail) VALUES(%s,%s,%s,%s)",
            (entry, source, row["slug"], Jsonb(detail)),
        )
        with pg.cursor() as cursor:
            cursor.executemany(
                "INSERT INTO viewer.catalogue_file(id,entry,location,stem) VALUES(%s,%s,%s,%s)",
                [
                    (key, entry, f"{prefix}/{folder.name}/{name}", stem)
                    for key, name, stem in registrations
                ],
            )
        count += 1
    return count


def import_catalogue(pg: psycopg.Connection, path: Path, source: str, root: Root) -> int:
    """Copy visible examples and register them with their entries under a new source name."""
    source = source.strip()
    if not source or source == "Type guide":
        raise ValueError("choose a catalogue name")
    with (
        closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db,
        pg.transaction(),
    ):
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        # Matches refer to example positions. Never replace or extend a published source.
        pg.execute("LOCK TABLE viewer.catalogue_entry IN SHARE ROW EXCLUSIVE MODE")
        if pg.execute(
            "SELECT 1 FROM viewer.catalogue_entry WHERE source=%s LIMIT 1", (source,)
        ).fetchone():
            raise ValueError("catalogue name already used")
        with ExitStack() as cleanup:
            folder = Path(tempfile.mkdtemp(dir=root.folder, prefix="catalogue-"))
            cleanup.callback(shutil.rmtree, folder)
            count = _publish(db, pg, source, folder, root.prefix.rstrip("/"))
            if not count:
                raise ValueError("empty catalogue")
            # A lost connection during COMMIT can leave the outcome unknown. Keep the files.
            cleanup.pop_all()
    return count


def main(argv: list[str] | None = None) -> int:
    """Publish the local collection without printing paths, notes or connection details."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("collection", type=Path, help="path to collection.sqlite")
    parser.add_argument("--source", required=True, help="new catalogue name shown to readers")
    parser.add_argument("--config", type=Path, required=True, help="viewer configuration")
    args = parser.parse_args(argv)
    try:
        settings = resolve(config.load(args.config).viewer, args.config.parent)
        root = settings.roots.get("examples")
        if not root or not settings.edit_dsn:
            parser.error("catalogue import needs edit_dsn_file and viewer.roots.examples")
        with psycopg.connect(settings.edit_dsn, connect_timeout=5) as pg:
            count = import_catalogue(pg, args.collection, args.source, root)
    except (
        psycopg.Error,
        sqlite3.Error,
        OSError,
        ValueError,
        TypeError,
        IndexError,
        OverflowError,
    ) as error:
        parser.exit(
            1,
            f"Catalogue import failed ({type(error).__name__}). Check the collection, new source name, examples folder and migrated viewer database.\n",
        )
    print(f"Published {count} catalogue entries.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
