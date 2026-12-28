"""Replace just one attributed reference snapshot from a local, complete JSON file."""

import json
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5

import psycopg
from psycopg.types.json import Jsonb

from airsweeper.config import ConfigError
from airsweeper.viewer.settings import Settings

_SOURCES = {
    "satnogs": ("SatNOGS DB transmitters", "https://db.satnogs.org/", "4.0"),
    "sondehub": ("SondeHub launch sites", "https://sondehub.org/", "2.0"),
}
_PREFIX = "reference:"


def reference(entry: dict) -> bool:
    """Match only the mirror's deterministic IDs, not personal entries with similar slugs."""
    slug = entry.get("slug", "")
    return slug.startswith(_PREFIX) and str(uuid5(NAMESPACE_URL, slug)) == entry["id"]


def _text(value: object) -> str:
    if (
        not isinstance(value, str)
        or not value.strip()
        or not value.isprintable()
        or len(value) > 300
    ):
        raise ValueError("Missing or invalid reference label.")
    return value.strip()


def _transmitter(row: dict) -> tuple[str, str, dict]:
    key = _text(row.get("uuid"))
    facts = {}
    for field, label in (
        ("downlink_low", "Downlink low"),
        ("downlink_high", "Downlink high"),
        ("uplink_low", "Uplink low"),
        ("uplink_high", "Uplink high"),
    ):
        freq = row.get(field)
        if freq is not None:
            if type(freq) is not int or freq <= 0:
                raise ValueError("Expected a positive frequency in Hz.")
            facts[label] = f"{freq:,} Hz"
    if row.get("mode"):
        facts["Mode"] = _text(row["mode"])
    if type(row.get("norad_cat_id")) is int:
        facts["NORAD catalogue"] = str(row["norad_cat_id"])
    return key, _text(row.get("description")), facts


def _site(key: str, row: dict) -> tuple[str, str, dict]:
    name = _text(row.get("station_name") or row.get("name"))
    point = row.get("position", [row.get("latitude"), row.get("longitude")])
    if not (
        isinstance(point, list)
        and len(point) >= 2
        and all(type(v) in (float, int) for v in point[:2])
        and -90 <= point[0] <= 90
        and -180 <= point[1] <= 180
    ):
        raise ValueError("Expected a launch site position.")
    return _text(key or name), name, {"Latitude": str(point[0]), "Longitude": str(point[1])}


def entries(kind: str, data: object) -> list[tuple]:
    """Select fields, keep attribution in every entry and refuse partial or empty replacements."""
    source, origin, version = _SOURCES[kind]
    if kind == "sondehub" and isinstance(data, dict):
        records = list(data.items())
    elif isinstance(data, list):
        records = [("", row) for row in data]
    else:
        raise ValueError("Expected a complete offline reference snapshot.")
    if not records:
        raise ValueError("An empty snapshot cannot replace the catalogue.")
    found = []
    seen = set()
    for index, row in records:
        if not isinstance(row, dict) or not row:
            raise ValueError("Expected an object per reference entry.")
        key, name, facts = _transmitter(row) if kind == "satnogs" else _site(index, row)
        if key in seen:
            raise ValueError("Repeated reference identifier.")
        seen.add(key)
        slug = _PREFIX + kind + ":" + key
        detail = {
            "name": name,
            "measurements": facts,
            "examples": [],
            "count": 0,
            "description": f"Selected fields from {source} contributors ({origin}). Adapted under CC BY-SA {version}: https://creativecommons.org/licenses/by-sa/{version}/",
        }
        found.append((uuid5(NAMESPACE_URL, slug), source, slug, Jsonb(detail)))
    return found


def mirror(settings: Settings, kind: str, path: Path | None) -> str:
    """Atomically replace this source, without modifying unrelated catalogues or recordings."""
    if not settings.edit_dsn:
        raise ConfigError("Reference imports need viewer.edit_dsn_file.")
    if not path or path.stat().st_size > 32 << 20:
        raise ValueError("Supply a complete local JSON snapshot of up to 32 MiB.")
    rows = entries(kind, json.loads(path.read_bytes()))
    source = _SOURCES[kind][0]
    try:
        with psycopg.connect(settings.edit_dsn, connect_timeout=5) as conn:
            conn.execute("LOCK TABLE viewer.catalogue_entry IN SHARE ROW EXCLUSIVE MODE")
            previous = conn.execute(
                """SELECT id,slug FROM viewer.catalogue_entry e WHERE source=%s AND starts_with(slug,%s)
                AND NOT reception AND NOT EXISTS (SELECT FROM viewer.catalogue_file WHERE entry=e.id)""",
                (source, _PREFIX + kind + ":"),
            )
            owned = [key for key, slug in previous if key == uuid5(NAMESPACE_URL, slug)]
            conn.execute("DELETE FROM viewer.catalogue_entry WHERE id=ANY(%s)", (owned,))
            with conn.cursor() as cur:
                cur.executemany(
                    "INSERT INTO viewer.catalogue_entry(id,source,slug,detail) VALUES(%s,%s,%s,%s)",
                    rows,
                )
    except psycopg.Error as error:
        raise ValueError(
            "Could not replace the snapshot. Check the viewer migrations and input."
        ) from error
    return f"{source}: imported {len(rows)} entries"
