"""Local benchmark files, shared by the command and the viewer download."""

from __future__ import annotations

import asyncio
import json
import math
from collections.abc import Callable
from uuid import UUID

from airsweeper.viewer import content, files, listening
from airsweeper.viewer.db import Database
from airsweeper.viewer.errors import Problem

# Use both the full key and recording for a saved answer. Neither alone suffices.
EVENT = "e.recording_id=r.id AND e.uid=left(s.key,32)::uuid AND e.event_key=s.key"
ALLOWED = f"p.name=ANY(%(audible)s) AND e.kind='call' AND NOT {content.ENCRYPTED}"
CALL = f"""JOIN recording r ON r.uid=s.recording JOIN event e ON {EVENT}
    JOIN call c ON c.event_id=e.id JOIN protocol p ON p.id=e.protocol_id AND {ALLOWED}"""
ANSWERED = f"""FROM viewer.listening_round s JOIN viewer.listening_test t ON t.id=s.test {CALL}
    WHERE t.seed IS NOT NULL AND t.kind IN ('words','transcript') AND s.answer IS NOT NULL"""


async def dataset(
    database: Database,
    source: files.Files,
    write: Callable[[str, bytes | bytearray], object],
    *,
    test: UUID | None,
    mode: str,
    minimum: float | None,
    maximum: float | None,
    limit: int,
) -> int:
    """Write only verified pairs. A failed read must not publish an incomplete benchmark."""
    if any(n is not None and not math.isfinite(n) for n in (minimum, maximum)) or (
        minimum is not None and maximum is not None and minimum > maximum
    ):
        raise Problem("bad_snr", "Choose a valid signal to noise range.")
    async with database.read(25) as conn:
        rows = await conn.execute(
            f"""SELECT s.key,s.recording,s.mode,s.snr_db,s.answer,s.choices {ANSWERED}
                AND c.mp3<>'' AND (%(test)s::uuid IS NULL OR s.test=%(test)s)
                AND (%(mode)s::text='' OR s.mode=%(mode)s)
                AND (%(min)s::float IS NULL OR s.snr_db >= %(min)s)
                AND (%(max)s::float IS NULL OR s.snr_db <= %(max)s)
                ORDER BY s.test,s.place""",
            {
                "audible": sorted(files.AUDIBLE),
                "test": test,
                "mode": mode,
                "min": minimum,
                "max": maximum,
            },
        )
        wanted = await rows.fetchall()
    manifest = bytearray()
    count = 0
    for key, rec, protocol, snr, vote, choices in wanted:
        reference = listening.reference(vote, choices)
        if not listening.normal(reference):
            continue
        clip = await source.audio(key, rec.hex)
        try:
            count += 1
            name = f"audio/{count:06d}.mp3"
            row = {
                "audio": name,
                "text": reference,
                "mode": protocol,
                "snr_db": snr,
                "sha256": clip.digest,
            }
            manifest.extend((json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n").encode())
            limit -= clip.size
            if len(manifest) > limit:
                raise Problem("too_large", "Choose fewer calls for the benchmark.", 413)
            await asyncio.to_thread(write, name, clip.data)
        finally:
            clip.space.free()
    if not count:
        raise Problem(
            "no_references", "No available calls have verified words in this selection.", 404
        )
    await asyncio.to_thread(write, "manifest.jsonl", manifest)
    return count
