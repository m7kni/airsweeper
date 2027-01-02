"""Compose extended query predicates around the existing search matcher.

The caller supplies the ordinary compiler. A branch contributes its full condition, never its
candidate hints, since an index hit for one branch need not occur in any other branch.
"""

from __future__ import annotations

import re
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any, Protocol

from psycopg import AsyncConnection

from airsweeper.viewer import content, ids, refresh
from airsweeper.viewer.media.catalogue import _ORDER as CLIP_ORDER
from airsweeper.viewer.query import match as matching
from airsweeper.viewer.query.filter import NEGATED, Field, Filter, Word
from airsweeper.viewer.query.match import Match
from airsweeper.viewer.refresh import search_items

_EXTRA_HAS = frozenset(("name", "clip"))
_OLD_NEGATED = {"types", "tags", "words"}
_NEW_KEYS = {f"exclude_{name}" for name in NEGATED - _OLD_NEGATED} | {
    "any_of",
    "all_of",
    "collections",
    "transcript_states",
    "band_ranges",
    "relative",
}
_PARAM = re.compile(r"%\((q\d+)\)s")
_NUMBER = r"^-?(0|[1-9][0-9]*)(\.[0-9]+)?([eE][+-]?[0-9]{1,3})?$"


class Compile(Protocol):
    async def __call__(
        self,
        conn: AsyncConnection,
        given: Filter,
        marker: int | None = None,
        *,
        hidden: bool = False,
        document: int | None = None,
    ) -> Match: ...


def extended(given: Filter) -> bool:
    """Whether the ordinary compiler needs a wrapper for this filter."""
    return bool(
        given.json().keys() & _NEW_KEYS
        or _EXTRA_HAS.intersection(given.has)
        or any(part.op != "=" for part in given.fields)
    )


def _take(outer: Match, inner: Match, *, branch: bool = False) -> tuple[str, str]:
    if inner.nothing:
        return "FALSE", "FALSE"
    bind = {
        name: outer.value(value) for name, value in inner.params.items() if name.startswith("q")
    }
    outer.params.update(
        {name: value for name, value in inner.params.items() if not name.startswith("q")}
    )

    def sql(value: str) -> str:
        return _PARAM.sub(lambda ref: bind[ref[1]], value)

    condition = sql(inner.where) or "TRUE"
    if branch:
        for word, scores in inner.ranks.items():
            outer.ranks.setdefault(word, []).extend(
                f"CASE WHEN {condition} THEN {sql(score)} ELSE 0 END" for score in scores
            )
    visible = sql(inner.frame_visible)
    return condition, f"(({condition}) AND ({visible}))"


def _compare(match: Match, path: str, part: Field) -> str:
    edge = match.value(part.value)
    number = match.value(_NUMBER)
    # jsonb numbers compare numerically, not as strings. Limit the possible conversion of a
    # string before casting it. Booleans, nulls and arbitrary text never count as measurements.
    return f"""EXISTS(SELECT FROM jsonb_array_elements(CASE jsonb_typeof({path})
        WHEN 'array' THEN {path} ELSE jsonb_build_array({path}) END) n(v)
        WHERE CASE jsonb_typeof(n.v)
        WHEN 'number' THEN n.v {part.op} to_jsonb({edge}::numeric)
        WHEN 'string' THEN CASE WHEN length(n.v#>>'{{}}')<=400 AND (n.v#>>'{{}}') ~ {number}
            THEN (n.v#>>'{{}}')::numeric {part.op} {edge}::numeric ELSE false END
        ELSE false END)"""


def _measured(match: Match, part: Field) -> tuple[str, str]:
    own = []
    for alias, keys in matching.field_paths(part.name):
        test = _compare(match, f"e.fields#>{match.value(list(keys))}::text[]", part)
        if part.name == "ps" and alias == "station":
            test = f"(e.protocol_id IN (SELECT id FROM protocol WHERE name='rds') AND {test})"
        own.append(test if content.shows(keys, part.value) else f"({matching._CLEAR} AND {test})")
    if part.name in matching._SHAPES:
        shape = matching._SHAPE.format(_compare(match, f"to_jsonb(h.{part.name})", part))
        own.append(f"(e.kind='signal' AND {shape})")
    names = [part.name, f"field.{part.name}", f"decoded.{part.name}"]
    subjects = f"d.subject=ANY({match.value(names)})"
    public = [name for name in names if content.shows(matching._correction_path(name), part.value)]
    if public != names:
        subjects += f" AND (d.subject=ANY({match.value(public)}::text[]) OR {matching._CLEAR_EDIT})"
    corrected = matching._EDITED.format(
        f" AND d.kind='correction' AND {subjects} AND {_compare(match, 'd.value', part)}"
    )
    return f"({' OR '.join(own)})", corrected


async def _has(conn: AsyncConnection, match: Match, kind: str) -> str:
    if kind == "name":
        named = [ids.Identity.parse(name) for name in await matching.names(conn)]
        if not named:
            return "FALSE"
        scoped = [one for one in named if one.scheme != "channel" and one.network]
        wide = [one for one in named if one.scheme != "channel" and not one.network]
        channels: list[tuple[int, tuple[str, ...]]] = []
        for one in named:
            if (
                one.scheme == "channel"
                and one.value.isascii()
                and one.value.isdecimal()
                and len(one.value) <= 16
                and (protocols := matching.protocol_aliases(one.network))
            ):
                channels.append((int(one.value), protocols))
        parts: list[str] = []
        if scoped:
            schemes = match.value([one.scheme for one in scoped])
            networks = match.value([one.network for one in scoped])
            values = match.value([one.value for one in scoped])
            parts.append(f"""EXISTS(SELECT FROM event_party x JOIN party p ON p.id=x.party_id
                WHERE x.event_id=e.id AND (p.scheme,p.network,p.value) IN
                (SELECT * FROM unnest({schemes}::text[],{networks}::text[],{values}::text[])))""")
        if wide:
            schemes = match.value([one.scheme for one in wide])
            values = match.value([one.value for one in wide])
            parts.append(f"""EXISTS(SELECT FROM event_party x JOIN party p ON p.id=x.party_id
                WHERE x.event_id=e.id AND (p.scheme,p.value) IN
                (SELECT * FROM unnest({schemes}::text[],{values}::text[])))""")
        if channels:
            pairs = list(
                dict.fromkeys(
                    (hz, protocol) for hz, protocols in channels for protocol in protocols
                )
            )
            frequencies = match.value([hz for hz, _ in pairs])
            names = match.value([name for _, name in pairs])
            parts.append(f"""EXISTS(SELECT FROM protocol p WHERE p.id=e.protocol_id
                AND (e.freq_hz,p.name) IN
                (SELECT * FROM unnest({frequencies}::bigint[],{names}::text[])))""")
        return f"({' OR '.join(parts)})" if parts else "FALSE"
    assert kind == "clip"
    tables = {"viewer_derived.clip_set", "viewer_derived.clip"}
    if not tables <= await refresh.existing(conn, *tables):
        return "FALSE"
    at = "coalesce(e.sample_start,round(extract(epoch FROM e.t-r.start)*s.rate_hz))::bigint"
    # This checks the indexed clip, not whether it can be downloaded. The media catalogue
    # rechecks file existence and the complete protected sample range when opening it.
    return f"""({matching._CLEAR} AND EXISTS(SELECT FROM LATERAL (
        SELECT id,state,rate_hz,longest FROM viewer_derived.clip_set s
        WHERE s.recording=r.uid AND s.attempt IS NOT NULL ORDER BY {CLIP_ORDER} LIMIT 1) s
        JOIN viewer_derived.clip b ON b.set_id=s.id
        WHERE s.state='available' AND b.state='available' AND s.rate_hz>0
            AND b.first BETWEEN {at}-s.longest AND {at} AND b.first+b.samples>{at}
            AND (b.kept IS NULL OR b.kept @> {at}) AND abs(b.centre_hz-e.freq_hz)<=b.width_hz/2))"""


def _visible_words(match: Match) -> None:
    """A v2 branch cannot match a stale private word when it is used in an alert."""
    for term in match.terms:
        if not isinstance(term.asked, Word) or term.asked.place not in (
            "",
            "text",
            "said",
            "place",
        ):
            continue
        details = [matching._CLEAR]
        if not term.asked.place:
            details.append(matching._ROW.format(term.columns["type"]))
            details.extend(matching._ITEM.format(sql) for sql in term.edits.values())
            if term.people:
                parties = matching._numbers([one.party for one in term.people])
                details.append(matching._PARTY.format(parties, ""))
        match.add(f"({' OR '.join(details)})")


async def _predicates(conn: AsyncConnection, match: Match, given: Filter, base: Compile) -> None:
    if given.band_ranges:
        match.add(
            f"({' OR '.join(matching._frequency(match, 'e', part) for part in given.band_ranges)})"
        )
    for name in given.collections:
        asked = match.value(name)
        # Quoted intentionally: a rule trial replaces item edits with its temporary slots,
        # not global definitions such as a collection.
        match.add(f"""EXISTS(SELECT FROM viewer."edit" d WHERE d.kind='collection' AND d.source='hand'
            AND lower(d.value->>'name')=lower({asked}) AND d.value->'items' @>
            jsonb_build_array(jsonb_build_object('key',e.event_key,'recording',replace(r.uid::text,'-',''))))""")
    if given.transcript_states:
        states = match.value(list(given.transcript_states))
        state = await matching.transcript(conn, match)
        match.add(
            f"e.kind='call' AND EXISTS(SELECT FROM call c WHERE c.event_id=e.id AND ({state})=ANY({states}))"
        )
        match.nothing |= match.kinds is not None and "call" not in match.kinds
        match.kinds = ("call",)
    for kind in given.has:
        if kind in _EXTRA_HAS:
            match.add(await _has(conn, match, kind))
    exact = iter(match.corrected)
    match.corrected = []
    for part in given.fields:
        if part.op == "=":
            match.corrected.append(next(exact))
        else:
            own, corrected = _measured(match, part)
            match.add(f"({own} OR {matching._ITEM.format(corrected)})", plain=own)
            match.corrected.append(corrected)

    async def veto(**values: Any) -> None:
        positive = await base(
            conn, Filter(routine=True, mode=given.mode, **values), document=match.document
        )
        condition, _ = _take(match, positive)
        match.add(f"({condition}) IS NOT TRUE")

    for name in sorted(
        NEGATED - _OLD_NEGATED - {"fields", "has", "identities", "encrypted", "readings"}
    ):
        if values := getattr(given, f"exclude_{name}"):
            await veto(**{name: values})
    if given.exclude_encrypted is not None:
        await veto(encrypted=given.exclude_encrypted)
    for identity in given.exclude_identities:
        await veto(identities=(identity,))
    for kind in given.exclude_has:
        if kind in _EXTRA_HAS:
            match.add(f"({await _has(conn, match, kind)}) IS NOT TRUE")
        else:
            await veto(has=(kind,))
    for part in given.exclude_fields:
        if part.op == "=":
            await veto(fields=(part,))
        else:
            own, corrected = _measured(match, part)
            match.add(f"({own} OR {matching._ITEM.format(corrected)}) IS NOT TRUE")
    for part in given.exclude_readings:
        await veto(readings=(part,))


async def _compile(
    conn: AsyncConnection,
    given: Filter,
    marker: int | None,
    document: int | None,
    hidden: bool,
    base: Compile,
    *,
    grouped: bool = False,
    earliest: datetime | None = None,
) -> Match:
    asked = {key: value for key, value in given.json().items() if key not in _NEW_KEYS}
    if group_has := _EXTRA_HAS.intersection(given.has):
        asked["has"] = [kind for kind in given.has if kind not in group_has]
    asked["fields"] = [one for one in asked.get("fields", ()) if "op" not in one]
    if grouped:
        asked["routine"] = True
    if given.snr_db is not None and not given.start and earliest:
        if given.end and given.end <= earliest:
            return Match(given, marker, document=document, nothing=True)
        asked["from"] = earliest
    match = await base(
        conn,
        Filter.read(asked),
        marker,
        document=document,
        hidden=hidden and not grouped,
    )
    match.filter = given
    if match.nothing:
        return match
    await _predicates(conn, match, given, base)
    _visible_words(match)

    if not grouped:
        return match
    shown: list[str] = []
    if given.routine or given.kinds or given.message_group or match.position:
        shown.append("TRUE")
    else:
        if match.terms or match.edits:
            shown.append(matching._ITEM.format(matching._EDITED.format("")))
        if any("place" in term.columns for term in match.terms):
            shown.append(search_items.LABELLED_FRAME)
    inherited = max(filter(None, (given.start, earliest)), default=None)

    async def condition(part: Filter) -> str:
        built = await _compile(
            conn,
            replace(part, mode=given.mode),
            None,
            document,
            hidden,
            base,
            grouped=True,
            earliest=inherited,
        )
        sql, visible = _take(match, built, branch=True)
        if built.frame_visible != "FALSE":
            shown.append(visible)
        return sql

    if given.any_of:
        terms = [await condition(part) for part in given.any_of]
        match.nothing |= all(term == "FALSE" for term in terms)
        match.add(f"({' OR '.join(terms)})")
    for part in given.all_of:
        term = await condition(part)
        match.nothing |= term == "FALSE"
        match.add(f"({term})")
    match.frame_visible = "TRUE" if "TRUE" in shown else " OR ".join(shown) or "FALSE"
    return match


async def compile(
    conn: AsyncConnection,
    given: Filter,
    marker: int | None = None,
    *,
    hidden: bool = False,
    document: int | None = None,
    now: datetime | None = None,
    base: Compile,
) -> Match:
    """Build a match with the same boundary for every branch and relative time window."""
    if not extended(given):
        return await base(conn, given, marker, hidden=hidden, document=document)
    grouped = bool(given.any_of or given.all_of)
    match = await _compile(
        conn, given.at(now or datetime.now(UTC)), marker, document, hidden, base, grouped=grouped
    )
    if grouped and hidden:
        match.nothing |= match.frame_visible == "TRUE"
        match.add(f"(e.kind='frame' AND ({match.frame_visible}) IS NOT TRUE)")
        match.kinds = ("frame",)
    elif grouped and match.frame_visible != "TRUE":
        match.add(f"(e.kind<>'frame' OR ({match.frame_visible}))")
    return match
