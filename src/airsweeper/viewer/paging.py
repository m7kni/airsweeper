"""Newest-first pages that hold still while new recordings are loaded.

A page ends at a time and a key, never at a row count. The first page also fixes a marker: the
highest event number at that moment. Later pages leave out anything above it. Every loader takes
one lock before it draws event numbers and keeps it until it commits, so an item that appears
later always has a higher number.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
import struct
from collections.abc import Mapping
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, LiteralString
from uuid import UUID

from psycopg import AsyncConnection
from psycopg.rows import dict_row

from airsweeper.viewer.errors import Problem

COUNTED = 10_000
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_PLACE = struct.Struct(">Qq16s16s")
_DOCUMENT = struct.Struct(">Q")
_ANCHOR = struct.Struct(">Bq")
_SIZES = (_PLACE.size, _PLACE.size + _DOCUMENT.size)
_TEMPORARY = secrets.token_bytes(32)
_KEY = ContextVar("paging_key", default=_TEMPORARY)
_NIL = UUID(int=0)


@dataclass(frozen=True, slots=True)
class _Place:
    marker: int
    t: datetime = _EPOCH
    uid: UUID = _NIL
    recording: UUID = _NIL
    document: int | None = None
    anchor: datetime | None = None

    def later(self, *, transcripts: bool, events: bool = False) -> tuple[LiteralString, int]:
        """The IDs to check for arrivals, including old calls with new words."""
        if transcripts and self.document is not None:
            if events:
                return (
                    """id IN (SELECT id FROM event WHERE id>%(_event_marker)s
                        UNION ALL SELECT event_id FROM document WHERE part='transcript' AND id>%(_marker)s
                        UNION ALL SELECT d.event_id FROM first_words f JOIN document d ON d.id=f.document_id
                        WHERE f.arrival>%(_marker)s)""",
                    self.document,
                )
            return (
                """id IN (SELECT event_id FROM document WHERE part='transcript' AND id>%(_marker)s
                    UNION ALL SELECT d.event_id FROM first_words f JOIN document d ON d.id=f.document_id
                    WHERE f.arrival>%(_marker)s)""",
                self.document,
            )
        return "id>%(_marker)s", self.marker


@dataclass(frozen=True, slots=True)
class Page:
    items: list[dict[str, Any]]
    after: str | None  # give this back for the next page; None at the end
    marker: str  # give this to arrivals()


def _mask(nonce: bytes, size: int) -> bytes:
    return hashlib.shake_256(_KEY.get() + nonce).digest(size)


def _xor(a: bytes, b: bytes) -> bytes:
    return bytes(x ^ y for x, y in zip(a, b, strict=True))


def _seal(place: _Place) -> str:
    """Hide the marker, because it is a row number. Use the current viewer's key."""
    micros = (place.t - _EPOCH) // timedelta(microseconds=1)
    plain = _PLACE.pack(place.marker, micros, place.uid.bytes, place.recording.bytes)
    if place.document is not None:
        plain += _DOCUMENT.pack(place.document)
    if place.anchor is not None:
        plain += _ANCHOR.pack(1, (place.anchor - _EPOCH) // timedelta(microseconds=1))
    tag = hmac.digest(_KEY.get(), plain, "sha256")
    return base64.urlsafe_b64encode(tag + _xor(plain, _mask(tag, len(plain)))).rstrip(b"=").decode()


def _open(text: str) -> _Place:
    try:
        raw = base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
        size = len(raw) - 32
        if size not in (*_SIZES, *(one + _ANCHOR.size for one in _SIZES)):
            raise ValueError
        tag, plain = raw[:32], _xor(raw[32:], _mask(raw[:32], size))
    except ValueError:
        tag, plain = b"", b""
    if not hmac.compare_digest(tag, hmac.digest(_KEY.get(), plain, "sha256")):
        raise Problem("list_expired", "This list has expired. Load it again from the start.", 410)
    marker, micros, uid, recording = _PLACE.unpack_from(plain)
    anchor = None
    if len(plain) not in _SIZES:
        version, ticks = _ANCHOR.unpack_from(plain, len(plain) - _ANCHOR.size)
        if version != 1:
            raise Problem(
                "list_expired", "This list has expired. Load it again from the start.", 410
            )
        anchor = _EPOCH + timedelta(microseconds=ticks)
        plain = plain[: -_ANCHOR.size]
    document = _DOCUMENT.unpack_from(plain, _PLACE.size)[0] if len(plain) > _PLACE.size else None
    return _Place(
        marker,
        _EPOCH + timedelta(microseconds=micros),
        UUID(bytes=uid),
        UUID(bytes=recording),
        document,
        anchor,
    )


def stamp(t: datetime) -> str:
    return t.astimezone(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")


async def monthly(conn: AsyncConnection) -> bool:
    row = await (
        await conn.execute(
            """SELECT to_regclass('radio.hot_event') IS NOT NULL
            AND to_regclass('event')=to_regclass('radio.event')"""
        )
    ).fetchone()
    return bool(row and row[0])


# The monthly event view in 0090 can make PostgreSQL sort every non-frame
# before taking one end of an index. Get each end from the three sources
# in one snapshot. Exclude the frame anchors just as the view does.
async def last_id(conn: AsyncConnection) -> int:
    query = "SELECT coalesce(max(id),0) FROM event"
    if await monthly(conn):
        # Only newer non-frames can beat the frame maximum. Without that
        # lower bound a backwards scan may step past millions of anchors.
        query = """WITH frames AS MATERIALIZED (
            SELECT greatest((SELECT max(id) FROM radio.frame),
                (SELECT max(id) FROM radio.archived_fact)) AS top)
            SELECT coalesce(greatest(top,(SELECT max(id) FROM radio.hot_event
                WHERE kind<>'frame' AND id>=coalesce(top,'-9223372036854775808'::bigint))),0)
            FROM frames"""
    row = await (await conn.execute(query)).fetchone()
    assert row
    return row[0]


async def times(conn: AsyncConnection) -> tuple[datetime | None, datetime | None]:
    query = "SELECT min(t),max(t) FROM event"
    if await monthly(conn):
        query = """SELECT min(first),max(last) FROM (
            SELECT min(t) AS first,max(t) AS last FROM radio.hot_event WHERE kind<>'frame'
            UNION ALL SELECT min(t),max(t) FROM radio.frame
            UNION ALL SELECT min(t),max(t) FROM radio.archived_fact) edges"""
    row = await (await conn.execute(query)).fetchone()
    assert row
    return row


async def page(
    conn: AsyncConnection,
    after: str | None = None,
    *,
    limit: int = 100,
    where: LiteralString = "TRUE",
    params: Mapping[str, Any] | None = None,
    columns: LiteralString = "",
) -> Page:
    """Read one page of items, each with its key, recording and time.

    "where" and "columns" are SQL over e (event) and r (recording), with values in "params".
    Give the same ones for every page of a list. Never select a row number. Use one read() for
    the call, so that the marker and the rows come from the same snapshot.
    """
    values = dict(params or {})
    if after:
        place = _open(after)
        start = """e.t<=%(_t)s AND (e.t,e.uid,r.uid)<(%(_t)s,%(_uid)s,%(_recording)s)"""
    else:
        place = _Place(await last_id(conn))
        start = "TRUE"
    values |= {
        "_marker": place.marker,
        "_t": place.t,
        "_uid": place.uid,
        "_recording": place.recording,
        "_limit": limit + 1,
    }
    extra = f",{columns}" if columns else ""
    async with conn.cursor(row_factory=dict_row) as cursor:
        await cursor.execute(
            f"""SELECT e.event_key AS key,r.uid AS recording,e.t AS t,e.uid AS _uid{extra}
            FROM event e JOIN recording r ON r.id=e.recording_id
            WHERE e.id<=%(_marker)s AND ({where}) AND {start}
            ORDER BY e.t DESC,e.uid DESC,r.uid DESC LIMIT %(_limit)s""",
            values,
        )
        rows = await cursor.fetchall()
    more, rows = len(rows) > limit, rows[:limit]
    following = None
    if more:
        last = rows[-1]
        following = _seal(_Place(place.marker, last["t"], last["_uid"], last["recording"]))
    for row in rows:
        del row["_uid"]
        row |= {"recording": row["recording"].hex, "t": stamp(row["t"])}
    return Page(rows, following, _seal(_Place(place.marker)))


async def arrivals(
    conn: AsyncConnection,
    marker: str,
    *,
    where: LiteralString = "TRUE",
    params: Mapping[str, Any] | None = None,
    transcripts: bool = False,
    events: bool = False,
) -> dict[str, Any]:
    """Count what was loaded since the first page. Above COUNTED, the count is "at least"."""
    place = _open(marker)
    later, edge = place.later(transcripts=transcripts, events=events)
    values = {
        **(params or {}),
        "_marker": edge,
        "_event_marker": place.marker,
        "_most": COUNTED + 1,
    }
    rows = await conn.execute(
        f"""SELECT count(*) FROM (SELECT FROM event e JOIN recording r ON r.id=e.recording_id
        WHERE e.{later} AND ({where}) LIMIT %(_most)s) found""",
        values,
    )
    row = await rows.fetchone()
    assert row
    return {"count": min(row[0], COUNTED), "state": "exact" if row[0] <= COUNTED else "at least"}
