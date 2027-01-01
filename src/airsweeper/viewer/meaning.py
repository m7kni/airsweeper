"""Quote eligible passages and search the listener's vectors with the viewer's filters."""

from __future__ import annotations

import hashlib
import secrets
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from psycopg import AsyncConnection

from airsweeper import listen_embed as sender
from airsweeper.viewer import embedding
from airsweeper.viewer.api.changes import tables
from airsweeper.viewer.db import Database
from airsweeper.viewer.errors import Problem
from airsweeper.viewer.refresh import coverage
from airsweeper.viewer.settings import Settings


async def collect(conn: AsyncConnection, recording: UUID, *, has_items: bool) -> None:
    """Keep lookup keys, never the text. Repeated readings count separately."""
    options = {"speech": True, "allowed": list(embedding.TYPES)}
    counts: dict[tuple, list] = {}
    if has_items:
        async for row in embedding.passages(conn, options, recording=recording):
            key = (row["id"], row["field"], row["digest"])
            if key not in counts:
                counts[key] = [row["id"], row["name"], row["field"], row["digest"], 1]
            else:
                counts[key][-1] += 1
    await conn.execute(
        "DELETE FROM viewer_derived.coverage_passage WHERE recording=%s", (recording,)
    )
    if counts:
        columns = [list(column) for column in zip(*counts.values(), strict=True)]
        await conn.execute(
            """INSERT INTO viewer_derived.coverage_passage
            SELECT %s,e.t::date,a.protocol,a.field,a.digest,e.id,e.t,a.items
            FROM unnest(%s::bigint[],%s::text[],%s::text[],%s::bytea[],%s::bigint[])
                a(event,protocol,field,digest,items)
            CROSS JOIN LATERAL (SELECT * FROM event WHERE id=a.event OFFSET 0) e""",
            (recording, *columns),
        )


@dataclass(frozen=True)
class Scan:
    """An unfinished estimate retains only a position and at most one batch of keys."""

    position: tuple
    revision: int
    remaining: int
    parts: dict[bytes, int]
    too_long: bool


def _quote(options: dict, parts: dict, tokens: int, rows: list, words: int = 0):
    quote = hashlib.sha256(str(options["revision"]).encode() + b"".join(parts)).hexdigest()
    return {
        "rows": rows,
        "tokens": tokens,
        "words": words,
        "count": len(parts),
        "quote": quote,
        "too_long": False,
        "after": None,
    }, parts


async def plan(
    conn: AsyncConnection,
    options: dict[str, Any],
    *,
    scans: dict[str, Scan],
    status: dict | None = None,
    after: str = "",
):
    """Quote the next bounded batch without sending text, once per distinct passage."""
    if not options["allowed"] or not options["configured"]:
        return _quote(options, {}, 0, [])
    if status is None:
        status = await coverage.status(conn)
    if status["loading"] and options["price"]:
        return _quote(options, {}, 0, [])
    groups: dict[tuple, dict] = {}
    rows = []
    remaining = options["daily"] - options["spent"]
    if options["price"]:
        remaining = min(remaining, int(options["left"] * 1000000 / options["price"]))
    scan = scans.get(after)
    if after and (
        not scan
        or not status["summary"]
        or scan.revision != options["revision"]
        or scan.remaining != remaining
    ):
        raise Problem("changed", "The estimate expired. Refresh coverage.", 409)
    candidates = following = None
    if status["summary"]:
        rows, candidates, following = await embedding.summary(
            conn, options, scan.position if scan else None
        )
        if scan:
            candidates.update(scan.parts)
    chosen = {}
    tokens = words = 0
    too_long = scan.too_long if scan else False
    async for part in embedding.passages(conn, options, candidates=candidates):
        digest = part["digest"]
        state = "ready" if part["ready"] else "failed" if part["updated"] else "waiting"
        if candidates is None:
            key = (part["day"], part["field"])
            row = groups.setdefault(
                key,
                {
                    "day": str(part["day"]),
                    "field": part["field"],
                    "model": options["model"],
                    "possible": 0,
                    "ready": 0,
                    "failed": 0,
                    "waiting": 0,
                    "updated": "",
                },
            )
            row["possible"] += 1
            row[state] += 1
            row["updated"] = max(
                row["updated"], part["updated"].isoformat() if part["updated"] else ""
            )
        if state != "waiting" or digest in chosen:
            continue
        # Even after today's tokens run out, distinguish a passage that
        # cannot fit on a fresh day from one that can wait until tomorrow.
        room = len(chosen) < embedding.BATCH and tokens < remaining
        if not room and too_long:
            continue
        n = sender.count_tokens(part["text"], options["price"])
        if n > options["daily"]:
            too_long = True
        elif room and tokens + n <= remaining:
            tokens += n
            words += len(part["text"].split())
            chosen[digest] = part["id"]
    preview, parts = _quote(options, chosen, tokens, rows or list(groups.values()), words)
    preview["too_long"] = too_long
    if following and len(chosen) < embedding.BATCH and tokens < remaining:
        # Keep cursors private to this viewer. A restart or eviction asks for a fresh estimate.
        if len(scans) >= 32:
            del scans[next(iter(scans))]
        key = secrets.token_urlsafe()
        scans[key] = Scan(following, options["revision"], remaining, chosen, too_long)
        preview.update(after=key, quote="")
    elif after:
        # Indexing replays just this last slice and rechecks all earlier picks.
        preview["quote"] = after + "." + preview["quote"]
    return preview, parts


async def index(db: Database, config: Settings, quote: str, scans: dict[str, Scan]) -> int:
    """Reject a changed preview. An uncertain send is never refunded."""
    if not isinstance(quote, str) or not quote:
        raise Problem("changed", "Check the estimate again before indexing.", 409)
    async with tables(db.read()) as conn:
        options = await embedding.settings(conn, config)
        preview, parts = await plan(conn, options, scans=scans, after=quote.rpartition(".")[0])
    if not parts or quote != preview["quote"]:
        raise Problem("changed", "Check the estimate again before indexing.", 409)
    count, _ = await embedding.send(config, options, parts)
    return count
