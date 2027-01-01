"""Index pictures already made by the satellite and amateur readers. A refresh never opens picture storage."""

from __future__ import annotations

import math
import re
from typing import Any
from uuid import UUID

from psycopg import AsyncConnection
from psycopg.types.json import Jsonb

from airsweeper.picture_rules import (
    AMATEUR_CHECKED,
    AMATEUR_MEASURED,
    DATV_CHECK,
    MOST_EDGE,
    MOST_PIXELS,
    PPM,
    SATELLITE_CHECK,
    SATELLITE_VARIANTS,
    valid_satellite_picture,
)
from airsweeper.viewer import content
from airsweeper.viewer.refresh import step

STEP = "pictures-v3"
MOST_SAMPLES = 10**15 - 1  # an exact integer in the browser and accepted by the signal API
_MOST_LINES = 512
_VERSION = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._+-]{0,79}")


def _number(value: Any, low: int, high: int) -> bool:
    return type(value) is int and low <= value <= high


def _lines(value: Any, height: int, total: int) -> Jsonb | None:
    """Keep only an explicit mapping to the source samples; don't guess a line rate."""
    if not isinstance(value, list) or len(value) > _MOST_LINES:
        return None
    lines = {}
    for part in value:
        if not isinstance(part, dict):
            return None
        row, first, samples = (part.get(name) for name in ("row", "first", "samples"))
        if (
            not _number(row, 0, height - 1)
            or row in lines
            or not _number(first, 0, total - 1)
            or not _number(samples, 1, total - first)
        ):
            return None
        lines[row] = {"row": row, "first": first, "samples": samples}
    return Jsonb([lines[row] for row in sorted(lines)])


@step(STEP)
async def rebuild(conn: AsyncConnection, recording: UUID) -> None:
    """Replace the catalogue for one recording from its current load."""
    await conn.execute("DELETE FROM viewer_derived.picture WHERE recording=%s", (recording,))
    rows = await conn.execute(
        f"""SELECT e.event_key,e.id,e.t,e.sample_start,e.freq_hz,p.name,d.name,d.version,
                  e.fields->>'check', e.fields->'decoded', r.rate,r.seconds
        FROM recording r JOIN event e ON e.recording_id=r.id
        JOIN protocol p ON p.id=e.protocol_id JOIN decoder d ON d.id=e.decoder_id
        LEFT JOIN call c ON c.event_id=e.id
        WHERE e.recording_id=(SELECT id FROM recording WHERE uid=%s) AND NOT {content.ENCRYPTED}
          AND ((e.kind='frame' AND e.checked='passed' AND p.name=ANY(%s) AND e.fields->'decoded' ? 'image')
            OR ((d.name='listen_amateur' OR (d.name='listen-wefax' AND p.name='wefax'))
              AND e.fields->'decoded' ? 'file'
              AND ((e.kind='signal' AND p.name=ANY(%s))
                OR (e.kind='frame' AND e.checked='passed' AND p.name=ANY(%s)))))
          AND octet_length((e.fields->'decoded')::text)<=65536""",
        (recording, list(SATELLITE_VARIANTS), list(AMATEUR_MEASURED), list(AMATEUR_CHECKED)),
    )
    pictures = []
    async for key, event, t, first, freq, mode, reader, version, check, data, rate, seconds in rows:
        if (
            not isinstance(data, dict)
            or data.get("type") != mode
            or not _VERSION.fullmatch(version)
        ):
            continue
        if mode in AMATEUR_MEASURED or mode in AMATEUR_CHECKED:
            name, width, height = (data.get(k) for k in ("file", "width_px", "height_px"))
            if (
                (mode in AMATEUR_MEASURED and data.get("certainty") != "measured")
                or (mode in AMATEUR_CHECKED and check != DATV_CHECK)
                or not isinstance(name, str)
                or not PPM.fullmatch(name)
                or name[:-4] != data.get("sha256")
            ):
                continue
            source, frames, channel = mode.upper(), 0, None
        else:
            source = data.get("variant")
            name, width, height, frames, channel = (
                data.get(field)
                for field in ("image", "width", "height", "frames_in_run", "channel")
            )
            if (
                check != SATELLITE_CHECK
                or reader != "packet-" + mode
                or not valid_satellite_picture(mode, source, name, frames)
                or frames > 2**31 - 1
            ):
                continue
        if (
            not _number(width, 1, MOST_EDGE)
            or not _number(height, 1, MOST_EDGE)
            or width * height > MOST_PIXELS
        ):
            continue
        total = (
            min(round(rate * seconds), MOST_SAMPLES)
            if rate and seconds and math.isfinite(seconds)
            else 0
        )
        lines = _lines(data.get("missing_lines"), height, total)
        channel = channel if _number(channel, 1, 64) else None
        pictures.append(
            (
                recording,
                key,
                event,
                t,
                first,
                freq,
                source,
                version,
                channel,
                width,
                height,
                frames,
                lines,
                name,
            )
        )
    if pictures:
        async with conn.cursor() as cursor:
            await cursor.executemany(
                """INSERT INTO viewer_derived.picture
                (recording,key,event,t,first,frequency,source,version,channel,width,height,frames,lines,filename)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                pictures,
            )
