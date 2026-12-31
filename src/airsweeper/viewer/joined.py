"""Prepare a complete conversation before returning any of its sound."""

from __future__ import annotations

import asyncio
import hashlib
import subprocess
import tempfile
import threading
from pathlib import Path

from psycopg import AsyncConnection

from airsweeper import listen_conversations
from airsweeper.viewer import content, files, ids, receptions, refresh
from airsweeper.viewer.errors import Problem
from airsweeper.viewer.query import conversations

_rendering = threading.Lock()
type Turn = tuple[str, str, str, float | None]


async def turns(conn: AsyncConnection, key: str, recording: str) -> list[Turn]:
    """Use the player's reception choices and order, across all pages of the conversation."""
    found = await ids.find(conn, key, recording)
    if found["several"]:
        raise Problem("several_items", "Choose a recording for this call.", 409)
    missing = Problem("no_conversation", "This call has no conversation.", 404)
    tables = {"radio.conversations", "radio.conversation_members"}
    if not found["items"] or await refresh.existing(conn, *tables) != tables:
        raise missing
    [item] = found["items"]
    membership = await conversations.membership(conn)
    group = await conn.execute(
        f"""SELECT m.conversation FROM {membership.relation} m JOIN event e ON e.id=m.call
        JOIN recording r ON r.id=e.recording_id WHERE e.uid=%s AND e.event_key=%s AND r.uid=%s""".encode(),
        (item["key"][:32], item["key"], ids.recording(item["recording"])),
    )
    if not (row := await group.fetchone()):
        raise missing
    members = await conn.execute(
        f"""SELECT e.event_key,r.uid,e.t,c.audio_seconds,m.copy_of,{content.ENCRYPTED}
        FROM ({await receptions.playback(conn, membership.relation)}) m CROSS JOIN LATERAL
            (SELECT * FROM event WHERE id=m.call AND kind='call' OFFSET 0) e
        JOIN recording r ON r.id=e.recording_id JOIN call c ON c.event_id=m.call
        ORDER BY m.ordinal""".encode(),
        {"conversation": row[0]},
    )
    result = []
    async for one, uid, start, seconds, copy, encrypted in members:
        if encrypted:
            raise Problem("encrypted", "This conversation includes an encrypted call.", 403)
        if copy is None:
            result.append((one, uid.hex, start.isoformat(), seconds))
    if not result:
        raise missing
    return result


def _render(parts: list[tuple[files.Audio, str, float | None]]) -> files.Audio:
    # Only private, already checked bytes go to FFmpeg, never paths from the search copy.
    if not _rendering.acquire(blocking=False):
        raise Problem("audio_busy", "Another conversation is being prepared.", 503, retry=True)
    try:
        with tempfile.TemporaryDirectory() as work:
            rows = []
            for index, (part, start, seconds) in enumerate(parts):
                path = Path(work) / f"{index}.mp3"
                path.write_bytes(part.data)
                rows.append((path, start, seconds))
            output = Path(work) / "conversation.mp3"
            listen_conversations.render_parts(rows, output)
            size = output.stat().st_size
            if not 0 < size <= files.MOST_AUDIO:
                raise ValueError("invalid output size")
            space = files.Space(size)
            data = bytearray(size)
            with output.open("rb") as sound:
                if sound.readinto(data) != size:
                    raise ValueError("incomplete output")
            return files.Audio(size, hashlib.sha256(data).hexdigest(), False, data, space)
    except OSError, ValueError, OverflowError, subprocess.SubprocessError:
        raise Problem("join_failed", "Could not prepare the conversation audio.", 503) from None
    finally:
        _rendering.release()


async def prepare(store: files.Files, ordered: list[Turn], *, cleaned: bool) -> files.Audio:
    """Check each turn at the normal audio gate, with one version and no fallback."""
    parts = []
    size = 0
    for key, recording, start, seconds in ordered:
        try:
            part = await store.audio(key, recording, cleaned=cleaned)
        except Problem as problem:
            error = problem.body["error"]
            message = f"Call {len(parts) + 1} of {len(ordered)}: {error['message']}"
            raise Problem(
                str(error["code"]), message, problem.status, retry=bool(error["retry"])
            ) from None
        size += part.size
        if size > files.MOST_AUDIO:
            raise Problem("audio_large", "The conversation is too large to download.", 413)
        parts.append((part, start, seconds))
    if len(parts) == 1:
        return parts[0][0]
    return await asyncio.to_thread(_render, parts)
