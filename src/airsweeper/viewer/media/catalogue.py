"""Which clips hold an item, which spectrum a recording has, and why a clip does not exist.

refresh/media.py fills the tables. An item is matched by recording, frequency and samples, and not
by its key, because a better decoder can give the same transmission another key.

Clips are only given out by for_item and at, and both refuse encrypted calls and excluded types. A
wide clip of something else can cover such an item, so finding a clip is not enough.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from uuid import UUID

import psycopg
from psycopg import AsyncConnection
from psycopg.rows import class_row, dict_row

from airsweeper.viewer import ids, refresh
from airsweeper.viewer.db import Database
from airsweeper.viewer.errors import Problem

MOST = 100  # clips for one item. A long call on a sampled channel has many

WHY = {
    "encrypted": "It is encrypted, or it lies in an encrypted call or network.",
    "excluded": "Signals of this type or band are left out.",
    "too_weak": "It was too weak.",
    "sampled": "The channel is busy, so only samples of it were kept.",
    "waiting": "No clips of this recording have been made yet.",
    "original_removed": "The original recording was removed, so no clip can be made.",
    "unreadable": "The clips of this recording are there but cannot be used.",
    "other": "The clips were made without it.",
}
_TWIN = "the same call was also read as encrypted"
# The texts in the format, and whether one holds for every item of that kind, type and frequency.
_TEXTS = (
    ("encrypted", True, r"carrier of a TETRA network that encrypts its traffic"),
    ("encrypted", False, r"encrypted|inside an encrypted call|TETRA slot in use for traffic.*"),
    ("encrypted", False, _TWIN),
    ("excluded", True, r"format not wanted: .*|digital TV band: spectrum only"),
    ("excluded", True, r".* band|.* channels?|Mode S|Mode S and ADS-B"),
    ("too_weak", False, r"under \S+ dB over noise"),
    ("sampled", False, r"busy channel: .*"),
)
# The short codes beside the texts, in sets that have them.
_SHORT = {
    "encrypted": ("encrypted", False),
    "encrypted-twin": ("encrypted", False),
    "encrypted-time": ("encrypted", False),
    "tetra-slot": ("encrypted", False),
    "tetra-carrier": ("encrypted", True),
    "format": ("excluded", True),
    "band": ("excluded", True),
    "weak": ("too_weak", False),
    "busy": ("sampled", False),
    "outside": ("other", False),
}


def meaning(detail: str, short: str | None = None) -> tuple[str, bool]:
    """The code for a reason in a clip set, and whether it rules out all items it is given for."""
    if short in _SHORT:
        return _SHORT[short]
    for code, always, text in _TEXTS:
        if re.fullmatch(text, detail):
            return code, always
    return "other", False


@dataclass(frozen=True, slots=True)
class Clip:
    """A clip and where its files are. The place is for the server only and is never sent."""

    plan: str
    ordinal: int
    attempt: int
    key: str
    first: int
    samples: int
    centre_hz: int
    width_hz: float
    rate_hz: int
    stored: int
    scale: float
    start: datetime
    bytes: int
    sha256: str
    meta_sha256: str
    state: str
    whole: bool  # it holds all of the item, not a part

    @property
    def folder(self) -> tuple[str, ...]:
        return self.plan, str(self.ordinal), str(self.attempt), "clips"


@dataclass(frozen=True, slots=True)
class Spectrum:
    plan: str
    ordinal: int
    attempt: int
    start: datetime
    seconds: float
    low_hz: int
    high_hz: int
    levels: list[dict[str, Any]]  # the finest first
    finest_hz: float | None
    finest_seconds: float | None
    bytes: int
    sha256: str
    index_sha256: str
    state: str


@dataclass(frozen=True, slots=True)
class Found:
    """The best clip comes first. Without a clip, "why" has at least one code of WHY."""

    clips: list[Clip] = field(default_factory=list)
    why: list[str] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class _Set:
    id: int
    rate_hz: int
    longest: int


# Two plans can hold the same recording. The one that the search copy shows comes first.
_ORDER = "s.published DESC,s.state='available' DESC,s.id DESC"


async def _set(conn: AsyncConnection, recording: UUID) -> _Set | str:
    """The clip set of a recording, or why there is none."""
    async with conn.cursor(row_factory=class_row(_Set)) as cursor:
        await cursor.execute(
            f"""SELECT id,rate_hz,longest FROM viewer_derived.clip_set s
            WHERE recording=%s AND attempt IS NOT NULL ORDER BY {_ORDER} LIMIT 1""",
            (recording,),
        )
        if found := await cursor.fetchone():
            return found
    rows = await conn.execute(
        """SELECT EXISTS(SELECT FROM viewer_derived.clip_set WHERE recording=%(recording)s),
            EXISTS(SELECT FROM viewer_derived.original_removed WHERE recording=%(recording)s)""",
        {"recording": recording},
    )
    row = await rows.fetchone()
    assert row
    refused, removed = row
    return "unreadable" if refused else "original_removed" if removed else "waiting"


# An encrypted item of the search copy: a call, or a message with a protected body.
_HIDDEN = """(e.encrypted OR coalesce(c.status LIKE 'encrypted%%',false)
    OR coalesce(e.fields->>'protected',e.fields->'decoded'->>'protected','false')
        NOT IN ('false','0',''))"""


async def _look(
    conn: AsyncConnection,
    recording: UUID,
    freq_hz: int,
    first: int,
    stop: int,
    kind: str,
    protocol: str,
    known: _Set,
    hold: tuple[int, int] | None = None,
) -> Found:
    """Find clips once the item itself is known to be clear. A clip must have all samples of "hold"."""
    rows = await conn.execute(
        """SELECT detail,short,sum(items) FROM viewer_derived.clip_skip
        WHERE set_id=%s AND freq_hz=%s AND kind=%s AND protocol=%s
        GROUP BY 1,2 ORDER BY 3 DESC,1,2""",
        (known.id, freq_hz, kind, protocol),
    )
    # A plain "encrypted" was said of other items: an encrypted one never gets here.
    given = [row[:2] async for row in rows if "encrypted" not in row[:2]]
    skips = [meaning(*one) for one in given]
    if never := [code for code, always in skips if always]:
        return Found(why=list(dict.fromkeys(never)))
    # Some items here were left out as encrypted, and the set does not say which. A clear one has a
    # clip with all of it, so a clip with only a part may touch one of the others.
    if hold is None and any(code == "encrypted" for code, _ in skips):
        hold = first, stop
    held = hold or (first, stop)
    async with conn.cursor(row_factory=class_row(Clip)) as cursor:
        await cursor.execute(
            """SELECT s.plan,s.ordinal,s.attempt,c.key,c.first,c.samples,c.centre_hz,c.width_hz,
                c.rate_hz,c.stored,c.scale,c.start,c.bytes,c.sha256,c.meta_sha256,
                CASE s.state WHEN 'available' THEN c.state ELSE s.state END AS state,
                c.first<=%(first)s AND c.first+c.samples>=%(stop)s
                    AND coalesce(c.kept @> int8range(%(first)s,%(stop)s),true) AS whole
            FROM viewer_derived.clip c JOIN viewer_derived.clip_set s ON s.id=c.set_id
            WHERE c.set_id=%(set)s AND c.first<%(stop)s AND c.first>=%(first)s-%(longest)s
                AND c.first+c.samples>%(first)s AND abs(c.centre_hz-%(freq)s)<=c.width_hz/2
                AND coalesce(c.kept && int8range(%(first)s,%(stop)s),true)
                AND (NOT %(strict)s OR c.first<=%(from)s AND c.first+c.samples>=%(to)s
                    AND coalesce(c.kept @> int8range(%(from)s,%(to)s),true))
            ORDER BY whole DESC,
                least(c.first+c.samples,%(stop)s)-greatest(c.first,%(first)s) DESC,c.width_hz,c.key
            LIMIT %(most)s""",
            {
                "set": known.id,
                "first": first,
                "stop": stop,
                "longest": known.longest,
                "freq": freq_hz,
                "most": MOST,
                "strict": hold is not None,
                "from": held[0],
                "to": held[1],
            },
        )
        if clips := await cursor.fetchall():
            return Found(clips)
    if hold:
        return Found(why=["encrypted"])
    return Found(why=list(dict.fromkeys(code for code, _ in skips)) or ["other"])


async def for_item(conn: AsyncConnection, key: str, recording: str = "") -> Found:
    """The clips that hold an item of the search copy, or why there is none."""
    found = await ids.find(conn, key, recording)
    if not found["items"]:
        raise Problem("no_item", "This item is not in the search copy.", 404)
    if found["several"]:
        message = "This key is in more than one recording. Say which one."
        raise Problem("several_items", message, 409)
    [item] = found["items"]
    where = ids.recording(item["recording"])
    rows = await conn.execute(
        f"""SELECT e.freq_hz,e.sample_start,extract(epoch FROM e.t-r.start)::float8,
            coalesce(e.seconds,0)::float8,e.kind::text,coalesce(p.name,''),{_HIDDEN}
        FROM event e JOIN recording r ON r.id=e.recording_id LEFT JOIN protocol p ON p.id=e.protocol_id
        LEFT JOIN call c ON c.event_id=e.id WHERE e.uid=%s AND e.event_key=%s AND r.uid=%s""",
        (item["key"][:32], item["key"], where),
    )
    row = await rows.fetchone()
    assert row, "both statements read one snapshot"
    freq_hz, first, second, seconds, kind, protocol, encrypted = row
    if encrypted:
        return Found(why=["encrypted"])
    known = await _set(conn, where)
    if isinstance(known, str):
        return Found(why=[known])
    if first is None:
        first = round(second * known.rate_hz)
    stop = first + max(1, round(seconds * known.rate_hz))
    kind = {"call": "call", "signal": "observation"}.get(kind, "message")
    return await _look(conn, where, freq_hz, first, stop, kind, protocol, known)


async def at(
    conn: AsyncConnection, recording: UUID, freq_hz: int, first: int, samples: int
) -> Found:
    """The same for a stretch of a recording, such as a faint burst, which is no item."""
    known = await _set(conn, recording)
    if isinstance(known, str):
        return Found(why=[known])
    stop = first + max(1, samples)
    # The clips leave out encrypted calls, except where a clear call shares the channel. A call
    # that was read both ways is no such clear call, and the set only says that there is one.
    rows = await conn.execute(
        f"""SELECT coalesce(bool_or(hidden),false),min(a) FILTER (WHERE NOT hidden)::bigint,
            max(b) FILTER (WHERE NOT hidden)::bigint,
            EXISTS(SELECT FROM viewer_derived.clip_skip WHERE set_id=%(set)s AND freq_hz=%(freq)s
                AND kind='call' AND (short='encrypted-twin' OR detail=%(twin)s))
        FROM (SELECT hidden,a,a+greatest(1,round(seconds*%(rate)s)) AS b FROM (
            SELECT {_HIDDEN} AS hidden,e.kind,coalesce(e.seconds,0)::float8 AS seconds,
                coalesce(e.sample_start,round(extract(epoch FROM e.t-r.start)*%(rate)s))::float8 AS a
            FROM event e JOIN recording r ON r.id=e.recording_id LEFT JOIN call c ON c.event_id=e.id
            WHERE r.uid=%(recording)s AND e.freq_hz=%(freq)s
                AND e.t>=r.start-interval '1 second'
                AND e.t<=r.start+(%(stop)s::float8/%(rate)s+1)*interval '1 second') one
            WHERE kind='call' OR hidden) heard
        WHERE a<%(stop)s AND b>%(first)s""",
        {
            "set": known.id,
            "twin": _TWIN,
            "recording": recording,
            "freq": freq_hz,
            "first": first,
            "stop": stop,
            "rate": known.rate_hz,
        },
    )
    row = await rows.fetchone()
    assert row
    hidden, start, end, twin = row
    if hidden and (twin or start is None):
        return Found(why=["encrypted"])
    # A clear call has a clip with all of it. One that was read both ways has not.
    hold = (min(first, start), max(stop, end)) if twin and start is not None else None
    return await _look(conn, recording, freq_hz, first, stop, "observation", "unknown", known, hold)


async def spectrum(conn: AsyncConnection, recording: UUID) -> Spectrum | None:
    """The stored spectrum of a recording. It covers all frequencies from the recording's start."""
    async with conn.cursor(row_factory=class_row(Spectrum)) as cursor:
        await cursor.execute(
            f"""SELECT s.plan,s.ordinal,s.attempt,s.start,p.seconds,p.low_hz,p.high_hz,p.levels,
                p.finest_hz,p.finest_seconds,p.bytes,p.sha256,p.index_sha256,
                CASE s.state WHEN 'available' THEN p.state ELSE s.state END AS state
            FROM viewer_derived.clip_set s JOIN viewer_derived.spectrum p ON p.set_id=s.id
            WHERE s.recording=%s ORDER BY {_ORDER} LIMIT 1""",
            (recording,),
        )
        return await cursor.fetchone()


async def health(db: Database) -> dict[str, Any]:
    """How many clips and spectrums there are, and how many files are missing or changed."""
    try:
        async with db.read(3) as conn:
            if not await refresh.existing(conn, "viewer_derived.clip_set"):
                return {"state": "not_set_up"}
            async with conn.cursor(row_factory=dict_row) as cursor:
                await cursor.execute(
                    """SELECT 'available' AS state,count(attempt) AS spectrums,
                        coalesce(sum(clips),0)::bigint AS clips,
                        (count(*) FILTER (WHERE state='missing'))::int AS sets_missing,
                        (count(*) FILTER (WHERE state='changed'))::int AS sets_changed,
                        (count(*) FILTER (WHERE refused IS NOT NULL))::int AS sets_refused,
                        (SELECT count(*) FROM viewer_derived.clip WHERE state='missing') AS clips_missing,
                        (SELECT count(*) FROM viewer_derived.clip WHERE state='changed') AS clips_changed,
                        (SELECT count(*) FROM viewer_derived.spectrum WHERE state<>'available')
                            AS spectrums_damaged
                    FROM viewer_derived.clip_set"""
                )
                found = await cursor.fetchone()
                assert found
                return found
    except Problem, psycopg.Error:
        return {"state": "unavailable"}
