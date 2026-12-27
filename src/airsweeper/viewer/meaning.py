"""Opt-in local simulation of indexing and querying. No endpoint or credential settings."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, replace
from typing import Any

from psycopg import AsyncConnection
from psycopg.rows import dict_row

from airsweeper.listen_embed import prose
from airsweeper.viewer import content, refresh
from airsweeper.viewer.api.changes import tables
from airsweeper.viewer.api.items import _Item
from airsweeper.viewer.db import Database
from airsweeper.viewer.errors import Problem
from airsweeper.viewer.query import Filter, match

MODEL = "Word groups 1"
TYPES = ("pocsag", "flex", "dmr")
BATCH = 100
_DAY = "(clock_timestamp() AT TIME ZONE 'UTC')::date"
_GROUPS = (
    "rain wet showers",
    "power electricity blackout",
    "car van vehicle",
    "fire flames smoke",
    "road street route",
    "help assistance rescue",
)
_CONCEPT = {word: group.split()[0] for group in _GROUPS for word in group.split()}
_STOP = {
    "a",
    "an",
    "and",
    "are",
    "for",
    "from",
    "have",
    "i",
    "in",
    "is",
    "it",
    "of",
    "on",
    "or",
    "please",
    "that",
    "the",
    "there",
    "this",
    "to",
    "will",
    "with",
}


def local(texts: list[str]) -> list[list[str]]:
    """A stand-in with a few synonyms. Persist neither passages nor query text."""
    return [
        sorted(
            {
                hashlib.sha256(_CONCEPT.get(word, word).encode()).hexdigest()
                for word in re.findall("[a-z]+", text.lower())
                if word not in _STOP
            }
        )
        for text in texts
    ]


async def settings(conn: AsyncConnection) -> dict[str, Any]:
    """Read the last choice and today's committed reservations."""
    async with conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(f"""SELECT enabled,speech,allowed,daily,revision,coalesce(words,0) spent
            FROM viewer_derived.meaning_settings LEFT JOIN viewer_derived.meaning_spend ON day={_DAY}""")
        row = await cur.fetchone()
        assert row is not None
        return {**row, "types": TYPES, "model": MODEL}


async def configure(conn: AsyncConnection, asked: dict[str, Any]) -> None:
    """Only a deliberate settings change enables the service. No indexing on save."""
    enabled, speech, allowed, daily = (
        asked.get(k) for k in ("enabled", "speech", "allowed", "daily")
    )
    if not (
        isinstance(enabled, bool)
        and isinstance(speech, bool)
        and isinstance(allowed, list)
        and all(name in TYPES for name in allowed)
        and type(daily) is int
        and 1 <= daily <= 1000000
    ):
        raise Problem(
            "bad_settings", "Choose text types and a daily limit from 1 to 1,000,000 words."
        )
    await conn.execute(
        """UPDATE viewer_derived.meaning_settings SET enabled=%s,speech=%s,
        allowed=%s,daily=%s,revision=revision+1""",
        (enabled, speech, allowed, daily),
    )


async def _reserve(db: Database, options: dict[str, Any], words: int) -> None:
    # A separate committed transaction. The row lock orders reservations with changes of policy.
    async with tables(db.edit()) as conn:
        await conn.execute("SET LOCAL synchronous_commit=on")
        if not await (
            await conn.execute(
                """SELECT one FROM viewer_derived.meaning_settings
            WHERE enabled AND revision=%s FOR UPDATE""",
                (options["revision"],),
            )
        ).fetchone():
            raise Problem(
                "off", "Meaning search is off or its settings changed. Check coverage first.", 409
            )
        held = await conn.execute(
            f"""INSERT INTO viewer_derived.meaning_spend AS b
            SELECT {_DAY},%s WHERE %s<=%s ON CONFLICT(day) DO UPDATE SET words=b.words+excluded.words
            WHERE b.words+excluded.words<=%s RETURNING words""",
            (words, words, options["daily"], options["daily"]),
        )
        if not await held.fetchone():
            raise Problem("limit", "Not enough words left today. Try Exact or Fuzzy.", 409)


@dataclass(frozen=True)
class Passage:
    key: str
    recording: str
    text: str
    field: str
    date: str
    digest: bytes
    status: str
    updated: str | None


async def passages(
    conn: AsyncConnection, options: dict[str, Any], given: Filter, concepts: list[str] | None = None
):
    """Check the live source even on a cache hit. No joined transcript headers or metadata."""
    found = await match.compile(conn, given)
    sources = """SELECT d.text,'Message' AS field FROM document d WHERE d.event_id=e.id
        AND d.part='message' AND e.kind='message' AND e.checked='passed'"""
    if options["speech"] and await refresh.existing(conn, "radio.transcript"):
        sources += """ UNION ALL SELECT t.text,'Transcript' FROM transcript t
            WHERE e.kind='call' AND t.event_key=e.event_key AND t.state='done'"""
    extra = "" if concepts is None else f"AND i.concepts && {found.value(concepts)}::text[]"
    sql = f"""SELECT e.event_key,r.uid,e.kind,e.fields,{content.ENCRYPTED} AS encrypted,r.path,c.mp3,e.t::date AS day,
        a.text,a.field,sha256(convert_to(a.text,'UTF8')) AS digest,i.updated,i.concepts IS NOT NULL AS ready
        FROM event e JOIN recording r ON e.recording_id=r.id JOIN protocol p ON p.id=e.protocol_id
        LEFT JOIN call c ON c.event_id=e.id CROSS JOIN LATERAL ({sources}) a
        LEFT JOIN viewer_derived.meaning_index i ON i.model={found.value(MODEL)}
            AND i.digest=sha256(convert_to(a.text,'UTF8'))
        WHERE NOT {content.ENCRYPTED} AND p.name=ANY({found.value(options["allowed"])}::text[])
        AND NOT EXISTS(SELECT FROM position o WHERE o.event_id=e.id)
        AND length(a.text) BETWEEN 16 AND 4096 AND ({found.where}) {extra}
        ORDER BY e.t DESC,e.uid,r.uid,a.field,a.text"""
    async with conn.cursor("passages", row_factory=dict_row) as cur:
        await cur.execute(sql.encode(), found.params)
        async for row in cur:
            text = row["text"]
            if not prose(text) or _Item(row, {}).hidden((), text):
                continue
            when = row["updated"]
            yield Passage(
                row["event_key"],
                row["uid"].hex,
                text,
                row["field"],
                str(row["day"]),
                row["digest"],
                "ready" if row["ready"] else "failed" if when else "waiting",
                when.isoformat() if when else None,
            )


async def plan(
    conn: AsyncConnection, options: dict[str, Any]
) -> tuple[dict[str, Any], list[Passage]]:
    """Count eligible passages and quote the next bounded batch, once per distinct text."""
    groups: dict[tuple[str, str], dict[str, Any]] = {}
    chosen: dict[bytes, Passage] = {}
    words = 0
    async for part in passages(conn, options, Filter()):
        row = groups.setdefault(
            (part.date, part.field),
            {
                "day": part.date,
                "field": part.field,
                "model": MODEL,
                "possible": 0,
                "ready": 0,
                "failed": 0,
                "waiting": 0,
                "updated": "",
            },
        )
        row["possible"] += 1
        row[part.status] += 1
        row["updated"] = max(row["updated"], part.updated or "")
        if part.status != "ready" and part.digest not in chosen and len(chosen) < BATCH:
            n = len(part.text.split())
            if words + n <= options["daily"] - options["spent"]:
                chosen[part.digest] = part
                words += n
    quote = hashlib.sha256(str(options["revision"]).encode() + b"".join(chosen)).hexdigest()
    return {
        "rows": list(groups.values()),
        "words": words,
        "count": len(chosen),
        "quote": quote,
    }, list(chosen.values())


def unavailable() -> Problem:
    return Problem("unavailable", "Meaning search is unavailable. Exact and Fuzzy still work.", 503)


async def index(db: Database, quote: str) -> int:
    """Reject a changed preview. An uncertain send is never refunded."""
    async with tables(db.read()) as conn:
        options = await settings(conn)
        preview, parts = await plan(conn, options)
    if not parts or quote != preview["quote"]:
        raise Problem("changed", "Check the estimate again before indexing.", 409)
    await _reserve(db, options, preview["words"])
    try:
        values = local([part.text for part in parts])
    except OSError:
        values = []
    async with tables(db.edit()) as conn, conn.cursor() as cur:
        await cur.executemany(
            """INSERT INTO viewer_derived.meaning_index AS i(model,digest,concepts)
                VALUES(%s,%s,%s) ON CONFLICT(model,digest) DO UPDATE SET updated=now(),concepts=excluded.concepts
                WHERE i.concepts IS NULL""",
            [(MODEL, part.digest, values[i] if values else None) for i, part in enumerate(parts)],
        )
    if not values:
        raise unavailable()
    return len(parts)


async def find(db: Database, typed: Filter, filters: Filter, consent: bool) -> dict[str, Any]:
    """Only unqualified query words go to the stand-in. All other filters stay local."""
    query = " ".join(word.text for word in typed.words if not word.place)
    if not query.strip() or not re.fullmatch(r"[a-zA-Z ]{1,500}", query):
        raise Problem(
            "words", "Enter ordinary words for meaning search. Use Exact for numbers or codes."
        )
    given = replace(typed, words=tuple(word for word in typed.words if word.place)).join(filters)
    async with tables(db.read()) as conn:
        options = await settings(conn)
        await match.compile(conn, given)
    words = len(query.split())
    if not consent:
        return {**options, "words": words, "query": query}
    await _reserve(db, options, words)
    try:
        concepts = local([query])[0]
    except OSError as error:
        raise unavailable() from error
    items = []
    async with tables(db.read()) as conn:
        if (await settings(conn))["revision"] != options["revision"]:
            raise Problem("changed", "The settings changed. Check coverage again.", 409)
        async for part in passages(conn, options, given, concepts):
            items.append(
                {
                    "key": part.key,
                    "recording": part.recording,
                    "field": part.field,
                    "date": part.date,
                    "passage": part.text,
                }
            )
            if len(items) > 50:
                break
    return {
        "items": items[:50],
        "more": len(items) > 50,
        "period": {key: value for key, value in given.json().items() if key in ("from", "to")},
    }
