"""Save catalogue groups in the same transaction as their survey signals."""

import json
import math
import sqlite3
from collections import Counter
from collections.abc import Callable
from dataclasses import fields
from uuid import UUID

import psycopg
from psycopg.types.json import Jsonb

from airsweeper.model import Measurements


def _signature(raw: str) -> Jsonb:
    data = json.loads(raw)
    if not (
        isinstance(data, dict)
        and isinstance(data.get("waveform"), list)
        and all(isinstance(mark, str) for mark in data["waveform"])
    ):
        raise ValueError("invalid survey signature")
    values = {field.name: data[field.name] for field in fields(Measurements)}
    for key, value in values.items():
        if key == "waveform" or (key in ("repeat_s", "line_hz") and value is None):
            continue
        if type(value) not in (float, int) or (
            isinstance(value, float) and not math.isfinite(value)
        ):
            raise ValueError("invalid survey measurement")
    return Jsonb(values)


def import_groups(
    pg: psycopg.Connection,
    db: sqlite3.Connection,
    snapshot: UUID,
    signal_key: Callable[[UUID, int], UUID],
) -> None:
    """Keep the survey's decisions, not a second estimate from rounded frequencies."""
    members = db.execute(
        "SELECT id,unknown_group FROM signal WHERE type IS NULL AND unknown_group IS NOT NULL"
    ).fetchall()
    sizes = Counter(group for _, group in members)
    (alone,) = db.execute(
        "SELECT count(*) FROM signal WHERE type IS NULL AND unknown_group IS NULL"
    ).fetchone()
    pg.execute(
        "INSERT INTO viewer_derived.survey_group_set(sweep,ungrouped) VALUES (%s,%s)",
        (snapshot, alone),
    )
    with pg.cursor().copy(
        "COPY viewer_derived.survey_group(sweep,number,signature,size) FROM STDIN"
    ) as copy:
        for number, raw, size in db.execute("SELECT id,signature,size FROM unknown_group"):
            if sizes.pop(number, 0) != size:
                raise ValueError("inconsistent survey group size")
            copy.write_row((snapshot, number, _signature(raw), size))
    with pg.cursor().copy(
        "COPY viewer_derived.survey_member(sweep,number,signal) FROM STDIN"
    ) as copy:
        for signal, number in members:
            copy.write_row((snapshot, number, signal_key(snapshot, signal)))
