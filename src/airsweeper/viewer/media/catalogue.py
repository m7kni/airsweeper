"""Which clips hold an item, which spectrum a recording has, and why a clip does not exist.

refresh/media.py fills the tables. An item is matched by recording, frequency and samples, and not
by its key, because a better decoder can give the same transmission another key.

Clips are only given out by _look, for for_item and at. It refuses excluded types, and every clip that
holds encrypted samples of the channel, wherever they are in the clip. hidden.py says which those are.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Any
from uuid import UUID

import psycopg
from psycopg import AsyncConnection
from psycopg.rows import class_row, dict_row

from airsweeper.viewer import content, ids, refresh
from airsweeper.viewer.db import Database
from airsweeper.viewer.errors import Problem
from airsweeper.viewer.media import hidden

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
# The texts in the format, and whether one holds for every item of that kind, type and frequency.
_TEXTS = (
    ("encrypted", True, r"carrier of a TETRA network that encrypts its traffic"),
    ("encrypted", False, r"encrypted|inside an encrypted call|TETRA slot in use for traffic.*"),
    ("encrypted", False, r"the same call was also read as encrypted"),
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


# The kind of an item as a clip set names it.
_KIND = "CASE e.kind WHEN 'call' THEN 'call' WHEN 'signal' THEN 'observation' ELSE 'message' END"


@dataclass(frozen=True, slots=True)
class _Asked:
    """What a clip is wanted for: an item of the search copy, or a stretch, which has no id."""

    recording: UUID
    freq_hz: int
    first: int
    stop: int
    kind: str
    protocol: str
    id: int | None = None


@dataclass(frozen=True, slots=True)
class _Skip:
    """Items that a set left out, on the channel that is asked about."""

    kind: str
    protocol: str
    freq_hz: int
    code: str
    always: bool
    said: bool  # a plain "encrypted", said of items that the search copy has as encrypted too

    def like(self, asked: _Asked) -> bool:
        """Whether the reason can be the one for what is asked. A stretch can be of any kind."""
        if asked.id is None:
            return self.freq_hz == asked.freq_hz
        return (self.kind, self.protocol, self.freq_hz) == (
            asked.kind,
            asked.protocol,
            asked.freq_hz,
        )

    def rules_out(self, asked: _Asked) -> bool:
        """Whether there can be no clip for what is asked, whatever clips there are.

        An excluded band or type holds for the frequency, whatever it was said of. A carrier of a
        network that encrypts holds for all that is not decoded: its control messages have clips.
        """
        if not self.always:
            return False
        if self.code == "excluded" or self.like(asked):
            return True
        return asked.kind == "observation" and (asked.id is None or self.freq_hz == asked.freq_hz)


async def _skips(conn: AsyncConnection, known: _Set, asked: _Asked) -> list[_Skip]:
    """What the set left out on the channel, the most frequent first."""
    rows = await conn.execute(
        """SELECT kind,protocol,freq_hz,detail,short FROM viewer_derived.clip_skip
        WHERE set_id=%s AND freq_hz BETWEEN %s AND %s
        GROUP BY 1,2,3,4,5 ORDER BY sum(items) DESC,1,2,3,4,5""",
        (known.id, asked.freq_hz - hidden.CARRIER, asked.freq_hz + hidden.CARRIER),
    )
    return [
        _Skip(kind, protocol, freq, *meaning(detail, short), "encrypted" in (detail, short))
        async for kind, protocol, freq, detail, short in rows
    ]


async def _left_out(
    conn: AsyncConnection, known: _Set, places: list[tuple[int, int, int]]
) -> list[bool]:
    """For each frequency and range, whether no clip around it holds all of it."""
    rows = await conn.execute(
        """SELECT NOT EXISTS(SELECT FROM viewer_derived.clip c WHERE c.set_id=%s
                AND c.first>=g.first-%s AND c.first<=g.first AND c.first+c.samples>=g.stop
                AND abs(c.centre_hz-g.freq)<=c.width_hz/2
                AND coalesce(c.kept @> int8range(g.first,g.stop),true))
        FROM unnest(%s::bigint[],%s::bigint[],%s::bigint[]) WITH ORDINALITY g(freq,first,stop,n)
        ORDER BY g.n""",
        (known.id, known.longest, *([one[n] for one in places] for n in range(3))),
    )
    return [row[0] async for row in rows]


async def _hidden(
    conn: AsyncConnection, known: _Set, asked: _Asked, skips: list[_Skip]
) -> tuple[list[hidden.Range], bool]:
    """The encrypted samples of the channel, and whether what is asked for is encrypted itself.

    media/hidden.py decides. Here is only what it decides from: the calls and the encrypted
    messages of the search copy, and the kinds of items that the set left out as encrypted.
    """
    marked = {
        (skip.kind, skip.protocol, skip.freq_hz)
        for skip in skips
        if skip.code == "encrypted" and not skip.said and not skip.always
    }
    left = [] if asked.id else [place for place in marked if place[0] != "call"]
    rows = await conn.execute(
        f"""SELECT e.id,e.freq_hz,
            coalesce(e.sample_start,round(extract(epoch FROM e.t-r.start)*%(rate)s))::bigint,
            e.seconds::float8,{content.ENCRYPTED},e.kind='call',coalesce(p.name,''),coalesce(e.frame_type,''),
            coalesce(c.slot::text,e.fields->'decoded'->>'slot'),e.fields->>'source',
            e.fields->>'destination',{_KIND}
        FROM (SELECT e.id FROM event e
                WHERE e.recording_id=(SELECT id FROM recording WHERE uid=%(recording)s)
                    AND e.kind='call'
                    AND e.freq_hz BETWEEN %(freq)s-%(reach)s AND %(freq)s+%(reach)s
            UNION ALL SELECT e.id FROM event e
                WHERE e.recording_id=(SELECT id FROM recording WHERE uid=%(recording)s)
                    AND e.kind<>'call' AND {content.MARKED}
                    AND e.freq_hz BETWEEN %(freq)s-%(carrier)s AND %(freq)s+%(carrier)s
            UNION SELECT e.id FROM unnest(%(kinds)s::text[],%(protocols)s::text[],%(places)s::bigint[])
                    g(kind,protocol,freq_hz)
                JOIN event e USING(freq_hz) LEFT JOIN protocol p ON p.id=e.protocol_id
                WHERE e.recording_id=(SELECT id FROM recording WHERE uid=%(recording)s)
                    AND e.kind<>'call' AND e.seconds>0
                    AND {_KIND}=g.kind AND coalesce(p.name,'')=g.protocol) near
        JOIN event e ON e.id=near.id JOIN recording r ON r.id=e.recording_id
        LEFT JOIN call c ON c.event_id=e.id LEFT JOIN protocol p ON p.id=e.protocol_id""",
        {
            "rate": known.rate_hz,
            "recording": asked.recording,
            "freq": asked.freq_hz,
            "reach": hidden.REACH,
            "carrier": hidden.CARRIER,
            "kinds": [kind for kind, _, _ in left],
            "protocols": [protocol for _, protocol, _ in left],
            "places": [freq for _, _, freq in left],
        },
    )
    heard, places, others = [], {}, {}
    async for id_, freq, first, seconds, secret, call, protocol, frame, *who, kind in rows:
        span = hidden.reach(first, seconds, known.rate_hz, call, protocol, frame)
        if not secret and not call:
            others[id_] = freq, *span
            continue
        heard.append(hidden.Heard(id_, freq, *span, secret, *who))
        if not secret:
            places[id_] = kind, protocol, freq
    ranges, secret = hidden.hidden(heard, asked.freq_hz)
    # Where the set left out items as encrypted, it does not say which. Mostly the search copy shows
    # why: there are encrypted samples in the item or so near that its clip was cut there. If not,
    # and no clip holds all of the item, the set knows more about it, and it counts as encrypted.
    # A call then hides its samples from everything. Any other item only rules out a stretch that
    # it is in, because clips of its neighbours were made with it in view.
    near = round(hidden.CUT * known.rate_hz)
    clear = lambda first, stop: not any(a - near < stop and b + near > first for a, b in ranges)
    doubtful = {
        one.id: (one.freq_hz, one.first, one.stop)
        for one in heard
        if places.get(one.id) in marked and one.id not in secret and clear(one.first, one.stop)
    }
    # Calls are judged one by one above. Other items often have no length, so a stretch may be one.
    mine = (asked.kind, asked.protocol, asked.freq_hz) in marked
    if asked.id is None:
        mine = bool(left)
    doubtful |= {
        id_: one
        for id_, one in others.items()
        if one[1] < asked.stop and one[2] > asked.first and clear(*one[1:])
    }
    if mine and clear(asked.first, asked.stop):
        doubtful[asked.id or 0] = asked.freq_hz, asked.first, asked.stop
    if doubtful:
        without = await _left_out(conn, known, list(doubtful.values()))
        lost = {id_ for id_, one in zip(doubtful, without, strict=True) if one}
        heard = [replace(one, encrypted=True) if one.id in lost else one for one in heard]
        if lost & {asked.id or 0, *others}:
            return [], True
        ranges, secret = hidden.hidden(heard, asked.freq_hz)
    return ranges, asked.id in secret


async def _look(conn: AsyncConnection, known: _Set, asked: _Asked) -> Found:
    skips = await _skips(conn, known, asked)
    if never := [skip.code for skip in skips if skip.rules_out(asked)]:
        return Found(why=list(dict.fromkeys(never)))
    ranges, secret = await _hidden(conn, known, asked, skips)
    if secret:
        return Found(why=["encrypted"])
    async with conn.cursor(row_factory=dict_row) as cursor:
        await cursor.execute(
            """SELECT s.plan,s.ordinal,s.attempt,c.key,c.first,c.samples,c.centre_hz,c.width_hz,
                c.rate_hz,c.stored,c.scale,c.start,c.bytes,c.sha256,c.meta_sha256,
                CASE s.state WHEN 'available' THEN c.state ELSE s.state END AS state,
                c.first<=%(first)s AND c.first+c.samples>=%(stop)s
                    AND coalesce(c.kept @> int8range(%(first)s,%(stop)s),true) AS whole,
                coalesce(c.kept,int8multirange(int8range(c.first,c.first+c.samples)))
                    && %(hidden)s::int8multirange AS hides
            FROM viewer_derived.clip c JOIN viewer_derived.clip_set s ON s.id=c.set_id
            WHERE c.set_id=%(set)s AND c.first<%(stop)s AND c.first>=%(first)s-%(longest)s
                AND c.first+c.samples>%(first)s AND abs(c.centre_hz-%(freq)s)<=c.width_hz/2
                AND coalesce(c.kept && int8range(%(first)s,%(stop)s),true)
            ORDER BY hides,whole DESC,
                least(c.first+c.samples,%(stop)s)-greatest(c.first,%(first)s) DESC,c.width_hz,c.key
            LIMIT %(most)s""",
            {
                "set": known.id,
                "first": asked.first,
                "stop": asked.stop,
                "longest": known.longest,
                "freq": asked.freq_hz,
                "most": MOST,
                "hidden": "{" + ",".join(f"[{first},{stop})" for first, stop in ranges) + "}",
            },
        )
        found = await cursor.fetchall()
    if clips := [Clip(**row) for row in found if not row.pop("hides")]:
        return Found(clips)
    if found or any(first < asked.stop and stop > asked.first for first, stop in ranges):
        return Found(why=["encrypted"])
    # A plain "encrypted" was said of other items: an encrypted one never gets here.
    why = [skip.code for skip in skips if skip.like(asked) and not skip.said]
    return Found(why=list(dict.fromkeys(why)) or ["other"])


async def for_item(conn: AsyncConnection, key: str, recording: str = "") -> Found:
    """The clips that hold an item of the search copy, or why there is none."""
    _, _, found = await _item(conn, key, recording)
    return found


async def _item(
    conn: AsyncConnection, key: str, recording: str
) -> tuple[_Asked, _Set | str, Found]:
    """Resolve the recording clock and the clip policy in one lookup for raw views."""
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
            coalesce(e.seconds,0)::float8,{_KIND},coalesce(p.name,''),{content.ENCRYPTED},e.id,r.rate
        FROM event e JOIN recording r ON r.id=e.recording_id LEFT JOIN protocol p ON p.id=e.protocol_id
        LEFT JOIN call c ON c.event_id=e.id WHERE e.uid=%s AND e.event_key=%s AND r.uid=%s""",
        (item["key"][:32], item["key"], where),
    )
    row = await rows.fetchone()
    assert row, "both statements read one snapshot"
    freq_hz, first, second, seconds, kind, protocol, encrypted, number, source_rate = row
    known = await _set(conn, where)
    rate = (source_rate or 1) if isinstance(known, str) else known.rate_hz
    if first is None:
        first = round(second * rate)
    stop = first + max(1, round(seconds * rate))
    asked = _Asked(where, freq_hz, first, stop, kind, protocol, number)
    if encrypted:
        return asked, known, Found(why=["encrypted"])
    if isinstance(known, str):
        return asked, known, Found(why=[known])
    return asked, known, await _look(conn, known, asked)


async def at(
    conn: AsyncConnection, recording: UUID, freq_hz: int, first: int, samples: int
) -> Found:
    """The same for a stretch of a recording, such as a faint burst, which is no item."""
    known = await _set(conn, recording)
    if isinstance(known, str):
        return Found(why=[known])
    stop = first + max(1, samples)
    asked = _Asked(recording, freq_hz, first, stop, "observation", "unknown")
    return await _look(conn, known, asked)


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
