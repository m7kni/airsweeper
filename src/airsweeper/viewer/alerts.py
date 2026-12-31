"""Preview and check the same follow, with one durable receipt per transmission.

Only an interactive preview or save looks through the archive. A refresh starts
with one recording. The history probes use the party, frequency and protocol
time indexes. No event number leaves the statement that resolves the copies.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from psycopg import AsyncConnection

from airsweeper.viewer import content, paging, receptions, refresh, unknown
from airsweeper.viewer.edits import items
from airsweeper.viewer.errors import Problem
from airsweeper.viewer.query import Filter, match, tunings, walk
from airsweeper.viewer.query.filter import Word

STEP = "watch_follows"  # after search, tag rules, tunings and unknowns
EXAMPLES = 5
_FIRST = ("group", "identity", "protocol")
type Rule = dict[str, Any]


def condition(asked: Rule) -> Rule:
    """Check the extra condition. The scope is the follow's ordinary Search filter."""
    when = asked.get("when", "match")
    result = {"when": when}
    if when == "word":
        result["word"] = Word(asked.get("word", "")).text
    elif when == "pause":
        minutes = asked.get("minutes")
        if type(minutes) is not int or not 1 <= minutes <= 525600:
            raise Problem("bad_pause", "Choose a pause of 1 to 525600 whole minutes.")
        result["minutes"] = minutes
    elif when == "similar":
        result["group"] = unknown.group(asked.get("group"))
    elif when not in (*_FIRST, "match", "rare"):
        raise Problem("bad_alert", "Choose when you want an alert.")
    return result


def _edges(monthly: bool, query: str, *, frames: bool = True, **parts: str) -> str:
    """Seek each branch separately as in paging.times, not a sort of the event view."""
    if not monthly:
        return query.format(source="event", scope="", **parts)
    return " UNION ALL ".join(
        f"({query.format(source=table, scope=scope, **parts)})"
        for table, scope in (
            ("radio.hot_event", "AND kind<>'frame'"),
            ("radio.frame", ""),
            ("radio.archived_fact", ""),
        )
        if frames or table != "radio.frame"
    )


def _first(when: str, local: bool, monthly: bool) -> str:
    """First in the archive, even when the follow has a narrower date or receiver.

    Keep a receipt for the subject too. A late import can change the earliest
    example of an already known identity. Public identities span networks.
    """
    if when == "protocol":
        scope = "AND p.id IN (SELECT protocol_id FROM here)" if local else ""
        # Seek by (protocol_id,t) first. Ordering by (t,id) directly lets the
        # planner walk a month's primary key even for an absent protocol.
        return f"""SELECT hit.id,'type:'||p.name AS subject,p.name AS label FROM protocol p CROSS JOIN LATERAL (
            SELECT id FROM ({_earliest(monthly, "p.id", ties=True)}) earliest ORDER BY t,id LIMIT 1
            ) hit WHERE p.name<>'unknown' {scope}"""
    role = "AND x.role='group'" if when == "group" else ""
    scope = (
        f"""WHERE (p.scheme,p.value) IN (SELECT q.scheme,q.value FROM here h CROSS JOIN LATERAL
            (SELECT party_id FROM event_party x WHERE x.event_id=h.id {role} OFFSET 0) x
            JOIN party q ON q.id=x.party_id)"""
        if local
        else ""
    )
    # Seek the first instant per physical party, then choose one representative
    # per public receipt, including when two networks reported at the same time.
    return f"""SELECT DISTINCT ON (p.scheme,p.value) hit.event_id AS id,
        'who:'||jsonb_build_array(p.scheme,p.value)::text AS subject,p.scheme||' '||p.value AS label
        FROM party p CROSS JOIN LATERAL (SELECT x.event_id,x.t FROM event_party x
            WHERE x.party_id=p.id {role} ORDER BY x.t FETCH FIRST ROW WITH TIES) hit
        CROSS JOIN LATERAL (SELECT * FROM event WHERE id=hit.event_id OFFSET 0) e
        JOIN recording r ON r.id=e.recording_id {scope}
        ORDER BY p.scheme,p.value,hit.t,e.uid,r.uid"""


def _earliest(monthly: bool, protocol: str, *, ties: bool = False) -> str:
    # Keep both index columns in the ordering. A single equality makes
    # protocol_id redundant to the planner, so a time-only index could win.
    # The strict bound also guarantees progress from the -infinity seed.
    after = "" if ties else "AND e.t>d.t AND e.t>=d.t+interval '1 day'"
    limit = "FETCH FIRST ROW WITH TIES" if ties else "LIMIT 1"
    return _edges(
        monthly,
        f"""SELECT id,t FROM {{source}} e
        WHERE e.protocol_id>={protocol} AND e.protocol_id<={protocol} {after} {{scope}}
        AND fields->'partial_decode' IS NULL ORDER BY protocol_id,t {limit}""",
    )


def _rare_days(monthly: bool) -> str:
    """Visit each occupied UTC day once, including days outside the search."""
    return f"""RECURSIVE days(protocol_id,t) AS (
        SELECT id,'-infinity'::timestamptz FROM protocol WHERE name<>'unknown'
        UNION ALL SELECT d.protocol_id,date_trunc('day',hit.t) FROM days d
        CROSS JOIN LATERAL (SELECT t FROM ({_earliest(monthly, "d.protocol_id")}) edges
            ORDER BY t LIMIT 1) hit WHERE d.t<'infinity'),
        rare AS MATERIALIZED (SELECT protocol_id,t::date FROM (
            SELECT protocol_id,t,lag(t,3) OVER (PARTITION BY protocol_id ORDER BY t) AS third
            FROM days WHERE isfinite(t)) occupied
            WHERE third IS NULL OR third<t-interval '30 days'),"""


def _daily_hits(monthly: bool, where: str, compiled: match.Match) -> str:
    """Apply the entire search before taking the first instant from each branch."""
    edges = _edges(
        monthly,
        """SELECT e.id,e.t,e.kind,e.freq_hz,e.event_key AS key,r.uid AS recording
        FROM {source} e CROSS JOIN LATERAL (
            SELECT * FROM recording WHERE id=e.recording_id OFFSET 0) r
        LEFT JOIN LATERAL (SELECT * FROM call WHERE event_id=e.id OFFSET 0) c ON true
        WHERE e.protocol_id>=d.protocol_id AND e.protocol_id<=d.protocol_id
            AND e.t>=d.t AND e.t<d.t+1 {scope} AND {where}
        ORDER BY e.protocol_id,e.t FETCH FIRST ROW WITH TIES""",
        # With implicit kinds an edit or word can bring a frame back.
        frames=bool(
            not compiled.kinds or "frame" in compiled.kinds or compiled.edits or compiled.terms
        ),
        where=where,
    )
    return f"""SELECT hit.*,p.name AS protocol FROM rare d JOIN protocol p ON p.id=d.protocol_id
        CROSS JOIN LATERAL (SELECT * FROM ({edges}) firsts ORDER BY t,id LIMIT 1) hit"""


# A reception choice, a replacement or an earlier import cannot make a second
# day. Keep the representative anchored for relinking, not for regrouping.
_DAILY = """units AS MATERIALIZED (
        SELECT DISTINCT ON (protocol,t::date) *,id AS unit FROM hits ORDER BY protocol,t::date,t,id),
    refs AS MATERIALIZED (SELECT unit,id,'rare:'||jsonb_build_array(protocol,t::date)::text AS ref FROM units)"""


async def _upgrade_rare(conn: AsyncConnection, follow: UUID) -> None:
    """Seed once from the direct item receipts kept by older viewers."""
    marker = await conn.execute(
        """INSERT INTO viewer.alert_key(follow,ref) VALUES (%s,'rare:daily')
        ON CONFLICT DO NOTHING RETURNING follow""",
        (follow,),
    )
    if not await marker.fetchone():
        return
    await conn.execute(
        """INSERT INTO viewer.alert_key(follow,ref)
        SELECT DISTINCT k.follow,'rare:'||jsonb_build_array(i.protocol,i.t::date)::text
        FROM viewer.alert_key k JOIN viewer.item i
            ON i.key=left(k.ref,-36) AND i.recording::text=right(k.ref,36)
        WHERE k.follow=%(follow)s AND i.protocol<>'unknown' ON CONFLICT DO NOTHING""",
        {"follow": follow},
    )


def _rare() -> str:
    """Three indexed seeks for different UTC days, not a count of every past frame."""
    edge = "date_trunc('day',e.t)"
    for _ in range(3):
        edge = f"""(SELECT date_trunc('day',v.t) FROM event v
            WHERE v.protocol_id=e.protocol_id AND v.t<{edge} AND v.fields->'partial_decode' IS NULL
            ORDER BY v.t DESC LIMIT 1)"""
    return f"""coalesce({edge}<date_trunc('day',e.t)-interval '30 days',true)"""


def _extra(rule: Rule, compiled: match.Match, monthly: bool) -> str:
    when = rule["when"]
    if when == "rare":
        return "p.name<>'unknown' AND (e.protocol_id,e.t::date) IN (SELECT * FROM rare)"
    if when == "similar":
        group = compiled.value(rule["group"])
        return f"""EXISTS(SELECT FROM viewer_derived.unknown_signal u
            WHERE u.recording=r.uid AND u.key=e.event_key AND coalesce({unknown.CHOICE},u.family)={group}::uuid)"""
    if when == "pause":
        # One precise identity means its activity on any channel. Otherwise
        # each matched frequency has its own clock. The first sighting is not a return.
        who = compiled.filter.identities
        if len(who) == 1 and who[0].id:
            if not compiled.terms[0].people:
                return "FALSE"
            parties = compiled.value([one.party for one in compiled.terms[0].people])
            previous = f"""SELECT v.t FROM event_party v WHERE v.party_id=ANY({parties}::bigint[])
                AND v.t<e.t ORDER BY v.t DESC LIMIT 1"""
        else:
            edges = _edges(
                monthly,
                """SELECT v.t FROM {source} v
                WHERE v.freq_hz>=e.freq_hz AND v.freq_hz<=e.freq_hz AND v.t<e.t {scope}
                AND v.fields->'partial_decode' IS NULL ORDER BY v.freq_hz DESC,v.t DESC LIMIT 1""",
            )
            previous = f"SELECT max(t) FROM ({edges}) edges"
        minutes = compiled.value(rule["minutes"])
        return f"({previous})<=e.t-{minutes}*interval '1 minute'"
    if when == "word":
        pattern = compiled.value(match._whole(rule["word"]))
        return f"""NOT {content.ENCRYPTED} AND EXISTS(SELECT FROM viewer_derived.search_item s
            WHERE s.recording=r.uid AND s.uid=e.uid AND s.event=e.id
            AND (s.transcript ~* {pattern} OR s.text ~* {pattern}) OFFSET 0)"""
    return "TRUE"


async def _copies(conn: AsyncConnection, *, archive: bool = False) -> str:
    """The same choice as Following, plus alternate tunings of a message or signal."""
    grouped = await refresh.existing(conn, "radio.conversation_members")
    # copy_of has no leading index. Restrict that lookup to the conversations
    # of these calls, including neighbours that did not match the search.
    nearby = (
        """conversation_members AS MATERIALIZED (
        SELECT call,copy_of,conversation FROM radio.conversation_members WHERE conversation IN (
            SELECT conversation FROM radio.conversation_members
            WHERE call IN (SELECT id FROM hits WHERE kind='call'))),"""
        if grouped
        else ""
    )
    links = await receptions.links(
        conn,
        "SELECT id,key,recording FROM hits WHERE kind IN ('call','message')",
        keyed=True,
        archive=archive,
    )
    tunes = await tunings.readings(conn, "SELECT id FROM hits WHERE kind<>'call'", None)
    return f"""{nearby}
        copies AS MATERIALIZED ({links}),
        tunes AS MATERIALIZED ({tunes}),
        units AS MATERIALIZED (SELECT h.*,coalesce(x.peer,g.best,h.id) AS unit
            FROM hits h LEFT JOIN copies x ON x.call=h.id AND x.preferred AND NOT x.separate
            LEFT JOIN tunes g ON g.id=h.id),
        refs AS MATERIALIZED (
            SELECT unit,id,key||recording::text AS ref FROM units
            UNION ALL SELECT u.unit,x.peer,x.ref FROM units u JOIN copies x ON x.call=u.id AND NOT x.separate
            UNION ALL SELECT u.unit,t.id,t.ref FROM units u JOIN tunes g ON g.id=u.id
                JOIN tunes t ON t.best=g.best)"""


async def evaluate(
    conn: AsyncConnection,
    given: Filter,
    rule: Rule,
    *,
    follow: UUID | None = None,
    recording: UUID | None = None,
    waiting: bool = False,
) -> Rule:
    """Count and sample in SQL. Save seeds the receipts without raising historical alerts."""
    compiled = await match.compile(conn, given)
    local = recording is not None
    # A partial frame must neither fire a follow nor change its history. Party
    # probes already exclude these frames because the writer creates no party.
    daily = rule["when"] == "rare"
    archive_rare = daily and not local
    history = rule["when"] in ("protocol", "pause") or archive_rare
    monthly = history and await paging.monthly(conn)
    where = [
        compiled.where or "TRUE",
        "e.fields->'partial_decode' IS NULL",
        "TRUE" if archive_rare else _extra(rule, compiled, monthly),
    ]
    # Never let stale index text or a place in a protected body trigger an alert.
    for term in compiled.terms:
        if not isinstance(term.asked, Word) or term.asked.place not in (
            "",
            "text",
            "said",
            "place",
        ):
            continue
        # A plain word can also match public details. Use the search predicate
        # for each edit, including its check on which correction fields are visible.
        details = [f"NOT {content.ENCRYPTED}"]
        if not term.asked.place:
            details.append(match._ROW.format(term.columns["type"]))
            details.extend(match._ITEM.format(sql) for sql in term.edits.values())
            if term.people:
                details.append(
                    match._PARTY.format(match._numbers([p.party for p in term.people]), "")
                )
        where.append(" OR ".join(details))
    source = "event"
    prefix = ""
    if local:
        # Keep the recording boundary inside the query even for a broad follow.
        # The planner can drop unused columns (including raw bytes) for each pass.
        prefix = """here AS NOT MATERIALIZED (SELECT * FROM event
            WHERE recording_id=(SELECT id FROM recording WHERE uid=%(rec)s) OFFSET 0),"""
        source = "here"
    if archive_rare:
        prefix = _rare_days(monthly)
    elif rule["when"] == "rare":
        # Do the three history probes once per type and day, not once per frame.
        prefix += f"""days AS MATERIALIZED (
            SELECT DISTINCT protocol_id,t::date AS t FROM {source} WHERE protocol_id IS NOT NULL),
            rare AS MATERIALIZED (SELECT e.* FROM days e WHERE {_rare()}),"""
    if not local:
        # Restrict preview and save to the usual candidates, not the day counts above.
        if rule["when"] in _FIRST:
            # First in the archive, then filter. Seek just those event IDs,
            # once even when several subjects share their first transmission.
            source = """(SELECT DISTINCT id FROM firsts) wanted
                CROSS JOIN LATERAL (SELECT * FROM event WHERE id=wanted.id OFFSET 0)"""
            where.append(await walk.candidates(conn, compiled))
        elif not daily and compiled.terms and not compiled.edits:
            source = await walk.follow_source(conn, compiled, live=False)
        else:
            where.append(await walk.candidates(conn, compiled))
    remember = "SELECT ref FROM refs"
    if daily:
        if local and follow:
            await _upgrade_rare(conn, follow)
        elif follow:
            remember += " UNION ALL SELECT 'rare:daily'"
    elif local:
        # A peer can be known before its recording is checked. Either receipt
        # prevents a new alert, but only a direct match has already been counted
        # or set aside. A save sets aside the whole baseline, including its peers.
        remember = """SELECT CASE WHEN id IN (SELECT id FROM hits) THEN ref
            ELSE 'peer:'||ref END AS ref FROM refs"""
    labels = "ARRAY[]::text[]"
    if rule["when"] in _FIRST:
        labels = "ARRAY(SELECT label FROM firsts WHERE id=fresh.id ORDER BY label LIMIT 5)"
        prefix += f"firsts AS MATERIALIZED ({_first(rule['when'], local, monthly)}),"
        if local:
            where.append("""EXISTS(SELECT FROM firsts f WHERE f.id=e.id AND NOT EXISTS(
                SELECT FROM viewer.alert_key k WHERE k.follow=%(follow)s AND k.ref=f.subject))""")
        remember += " UNION ALL SELECT subject FROM firsts"
        if local:
            remember += " WHERE id IN (SELECT id FROM here)"
    unseen = (
        """WHERE NOT EXISTS(SELECT FROM refs a JOIN viewer.alert_key k
        ON k.follow=%(follow)s AND k.ref IN (a.ref,'peer:'||a.ref) WHERE a.unit=u.unit)"""
        if local
        else ""
    )
    write = (
        f""", {items.remembering("SELECT DISTINCT id FROM refs")},
        saved AS (INSERT INTO viewer.alert_key(follow,ref)
        SELECT %(follow)s,ref FROM ({remember}) a ON CONFLICT DO NOTHING)"""
        if follow
        else ""
    )
    deferred = items.DEFERRED if follow else "ARRAY[]::jsonb[]"
    sample = f"""jsonb_build_object('key',key,'recording',replace(recording::text,'-',''),
        'kind',kind,'t',t,'freq_hz',freq_hz,'type',protocol,'first',{labels})"""
    # While snoozed keep the ordinary receipts, but do not add even a copy
    # to the unread set: separating it later must not resurrect a match.
    if (
        local
        and (until := rule.get("snoozed_until"))
        and datetime.fromisoformat(until) > datetime.now(UTC)
    ):
        unseen = "WHERE FALSE"
    elif local and not daily:
        # A receipt can belong to a baseline, a seen item or a still unread one.
        # Only the last can gain a matching copy. Keep it for later choices or
        # splits, inheriting the original's delivery state even before the next tick.
        write += f""", unread AS (
            SELECT x.call,bool_and(a.waiting) AS waiting FROM copies x
            JOIN viewer.alert_call a ON a.follow=%(follow)s AND a.recording=x.recording AND a.key=x.key
            WHERE NOT x.separate GROUP BY x.call),
        recorded AS (
            INSERT INTO viewer.alert_call(follow,recording,key,item,counted,waiting)
            SELECT %(follow)s,recording,key,{sample},counted,waiting FROM (
                SELECT u.*,coalesce(u.id=f.id,false) AS counted,coalesce(a.waiting,%(waiting)s) AS waiting
                FROM units u LEFT JOIN fresh f USING(unit) LEFT JOIN unread a ON a.call=u.id
                WHERE u.kind IN ('call','message') AND (f.id IS NOT NULL OR (
                    a.call IS NOT NULL AND NOT EXISTS(SELECT FROM viewer.alert_key k
                        WHERE k.follow=%(follow)s AND k.ref=u.key||u.recording::text)))
            ) fresh ON CONFLICT DO NOTHING)"""
    predicate = " AND ".join(f"({part})" for part in where)
    hits = (
        _daily_hits(monthly, predicate, compiled)
        if archive_rare
        else f"""SELECT e.id,e.t,e.kind,e.freq_hz,e.event_key AS key,r.uid AS recording,p.name AS protocol
            FROM {source} e JOIN recording r ON r.id=e.recording_id
            LEFT JOIN protocol p ON p.id=e.protocol_id LEFT JOIN call c ON c.event_id=e.id
            WHERE {predicate}"""
    )
    query = f"""WITH {prefix}hits AS MATERIALIZED ({hits}),
        {_DAILY if daily else await _copies(conn, archive=not local)},
        fresh AS MATERIALIZED (SELECT DISTINCT ON (unit) * FROM units u {unseen}
            ORDER BY unit,(id=unit) DESC,t,key,recording) {write}
        SELECT count(*),bit_xor(hashtextextended(key||recording::text,0)),
            ARRAY(SELECT {sample} FROM fresh ORDER BY t DESC,key,recording LIMIT %(examples)s),
            {deferred}
        FROM fresh"""
    params = compiled.params | {
        "rec": recording,
        "follow": follow,
        "examples": EXAMPLES,
        "waiting": waiting,
    }
    if not local and not daily:
        # A broad search can be estimated at a single row. Prefer set joins
        # between the materialised links, tunings and units even then. Lateral
        # index probes remain parameterised. Only this request's transaction
        # runs the archive query; a recording refresh keeps the usual planner.
        await conn.execute("SET LOCAL enable_nestloop=off")
        # Resolve each batch of event IDs before joining recordings. Otherwise
        # even the save's anchor lookup can hash all recordings once per ID.
        await conn.execute("SET LOCAL join_collapse_limit=1")
    [(count, check, examples, deferred_refs)] = await (
        await conn.execute(query.encode(), params)
    ).fetchall()
    await items.finish_remembering(conn, deferred_refs)
    return {"count": count, "check": check, "items": examples}
