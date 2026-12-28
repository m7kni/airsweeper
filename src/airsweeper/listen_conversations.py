"""Rebuild private conversations from stored calls without running a radio reader."""

import argparse
import importlib
import json
import math
import os
import sqlite3
import subprocess
import tempfile
import time
from collections import Counter
from contextlib import closing
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from itertools import chain
from pathlib import Path

from airsweeper import diagnostics, listen_store, telemetry
from airsweeper.harvest.copies import CARRIER, SHARE

VERSION = 4
# Keep the call and its original reading. A fragment up to 60 ms is
# too short to identify speech reliably, even with a high model score.
SHORT_SECONDS = 0.060
SHORT_WARNING = "too short to trust"
_REPLICA_BATCH_ROWS = 500
# Starting estimates, in seconds. No receiver setting is implied.
GAPS = {
    "dmr": 3,
    "p25": 3,
    "p25p2": 3,
    "tetra": 3,
    "usb": 8,
    "lsb": 8,
    "airband-am": 6,
    "military-am": 5,
    "am": 5,
    "nfm": 5,
    "marine-fm": 8,
    "business-fm": 6,
    "repeater-fm": 5,
    "short-fm": 6,
    "amateur-fm": 5,
}


def _label(value):
    if value is None or str(value).strip().lower() in ("", "unknown"):
        return None
    return str(value).strip()


@dataclass
class Part:
    call: int
    key: str
    start: datetime
    end: datetime
    channel: int
    mode: str
    speaker: str | None
    radio: str | None
    quality: tuple
    route: tuple
    reason: str
    recording: int
    clues: tuple  # what another reading of the same transmission may lack, but not contradict
    copy_of: int | None = None
    gap: float = 0
    tunings: list[Part] = field(default_factory=list)  # other readings of the same transmission
    grant_system: str | None = None
    restricted: bool = False
    conflicting_address: bool = False
    # Only the primary tuning of each other receiver contributes to a pause.
    receivers: tuple[Part, ...] = ()


def _part(row, grants=None):
    (
        call,
        key,
        start,
        hz,
        mode,
        slot,
        seconds,
        source,
        dest,
        mp3,
        fields,
        radio,
        encrypted,
        recording,
    ) = row
    f = json.loads(fields) if isinstance(fields, str) else fields
    if isinstance(start, str):
        start = datetime.fromisoformat(start)
    start = start.astimezone(UTC)
    end = start + timedelta(seconds=float(seconds or 0))
    src, dst = _label(source), _label(dest)
    system, reference = _label(f.get("system_id")), _label(f.get("call_id"))
    group = _label(f.get("talkgroup"))
    if f.get("group") is True:
        group = group or dst
    code = _label(f.get("code"))
    if f.get("colour") not in ("", None):
        code = f"CC {f['colour']}"
    # A DCS ring can start on different bits. Only equal sets of readings
    # identify the same ring. Partial intersections would bridge distinct codes.
    dcs = set()
    if code_value := _label(f.get("dcs_code")):
        dcs.add((code_value, f.get("inverted")))
        for reading in f.get("alternatives") or []:
            if isinstance(reading, dict) and reading.get("code"):
                dcs.add((str(reading["code"]), reading.get("inverted")))
    tone = (_label(f.get("ctcss_hz")), frozenset(dcs))
    # Missing evidence is never a wildcard. Even a network reference can be reused.
    conflict = group and (f.get("group") is False or (dst and dst != group))
    if conflict:
        # Inconsistent addressing is unsafe even when the reference matches.
        audience = ("unknown", key)
    elif group:
        audience = ("group", group)
    elif f.get("group") is False and src and dst:
        audience = ("private", *sorted((src, dst)))
    else:
        audience = ("unknown", dst, f.get("group"), src if not reference else None)
    grant_system = None
    if (
        grants
        and not (system or reference or conflict or encrypted)
        and end > start
        and (hint := grants.match(start, mode, hz, slot, src, dst, f))
    ):
        grant_system = system = hint[0]
        # A tuple cannot collide with a decoder's native string reference.
        reference = ("grant", hint[1])
        if mode in ("dmr", "p25"):
            audience = ("group", dst)
        reason = "channel grant"
    elif reference and system and not conflict:
        reason = "call identifier"
    elif audience[0] != "unknown":
        reason = audience[0]
    elif any(tone):
        reason = "channel and tone"
    elif slot is not None or code:
        reason = "channel and access"
    else:
        reason = "channel"
    # The channel is compared on its own, unless the network says where the call belongs.
    anywhere = bool(system and (reference or audience[0] != "unknown"))
    route = (anywhere, mode, system, reference, slot, code, tone, audience, encrypted)
    if end <= start or (f.get("group") is False and not (src and dst)):
        route += (key,)
    snr = f.get("snr_db")
    quality = (
        bool(mp3),
        float(snr) if snr not in (None, "") else -float("inf"),
        float(f.get("level_db") or -999),
        float(seconds or 0),
    )
    return Part(
        call,
        key,
        start,
        end,
        hz,
        mode,
        src,
        _label(radio) or _label(f.get("receiver")),
        quality,
        route,
        reason,
        recording,
        (
            *(encrypted or False, slot, code, src, group or dst, tone[0], tone[1] or None),
            *(system, reference, f.get("group")),
        ),
        grant_system=grant_system,
        restricted=bool(encrypted),
        conflicting_address=bool(conflict),
    )


def _near(first, part):
    return abs(first.channel - part.channel) < CARRIER


def _same(first, part):
    """Two tunings of the same recording with compatible observations."""
    seconds = min((one.end - one.start).total_seconds() for one in (first, part))
    shared = (min(first.end, part.end) - max(first.start, part.start)).total_seconds()
    return (
        _near(first, part)
        and shared > 0
        and shared >= SHARE * seconds
        and first.clues[0] == part.clues[0]
        and _compatible(first, part)
    )


def _best(parts):
    """The reading to hear: one with sound and nearly all of the time, then who, then quality."""

    def length(part):
        return (part.end - part.start).total_seconds()

    most = max(parts, key=lambda one: (one.quality[0], length(one)))
    whole = [
        one
        for one in parts
        if one.quality[0] == most.quality[0] and length(one) >= 0.9 * length(most)
        if one is most or _same(most, one)
    ]
    return max(whole, key=lambda one: (sum(c is not None for c in one.clues), one.quality))


def _compatible(a, b):
    # Check all known clues except the reader's restriction. A tuning with a
    # missing slot must not bridge two different slots.
    return all(
        x is None or y is None or x == y for x, y in zip(a.clues[1:], b.clues[1:], strict=True)
    )


def _route_reading(readings):
    """Use one observed route covering every known clue, never a composite."""
    if any(one.conflicting_address for one in readings):
        return None

    # A bare destination and an identified talk group can have the same value.
    # Include the actual audience too, so a private pair cannot stand for a group.
    def evidence(one):
        audience = one.route[7]
        clues = (*one.clues[1:], audience if audience[0] != "unknown" else None)
        return {(i, value) for i, value in enumerate(clues) if value is not None}

    facts = [evidence(one) for one in readings]
    required = set().union(*facts)
    return next((one for one, seen in zip(readings, facts, strict=True) if seen == required), None)


def _receivers(parts):
    """Match entire transmissions, not just the first tuning that happens to fit."""
    groups = []
    for part in parts:
        match = None
        for group in reversed(groups):
            if part.start - group[0].start > timedelta(milliseconds=100):
                break
            if all(
                other.mode == part.mode
                and _copy(other, part)
                and all(
                    _compatible(a, b)
                    for a in (other, *other.tunings)
                    for b in (part, *part.tunings)
                )
                for other in group
            ):
                match = group
                break
        if match is None:
            groups.append([part])
        else:
            match.append(part)
    for group in groups:
        readings = [one for p in group for one in (p, *p.tunings)]
        if len(readings) == 1:
            yield readings[0]
            continue
        if any(one.clues[0] for one in readings):
            best = max(group, key=lambda one: one.quality)
            for one in readings:
                one.restricted = True
                one.grant_system = None
            # Only positive-duration calls can be copies. Keep any extra
            # disambiguating suffix after the route's restriction flag.
            best.route = (*best.route[:8], True, *best.route[9:])
        else:
            # The best tuning for matching may have won on its route clues.
            # Prefer stronger sound from an equally whole turn by the same speaker.
            best = max(
                (
                    one
                    for part in group
                    for one in (part, *part.tunings)
                    if one.speaker == part.speaker and one.end - one.start >= part.end - part.start
                ),
                key=lambda one: one.quality,
            )
            route = _route_reading(readings)
            if route is None:
                best.route += (best.key,)
            else:
                best.route = route.route
                for one in readings:
                    one.reason = route.reason
        best.receivers = tuple(one for one in group if one.recording != best.recording)
        for one in readings:
            one.tunings = []
        best.tunings = [one for one in readings if one is not best]
        yield best


def _transmissions(parts, *, local=False):
    """Each transmission once, in UTC order, by its best reading. The others are its tunings.

    Compare timing and channel to the best tuning so small steps cannot reach the next
    channel. Local receiver matches also need agreement on all known tuning clues.
    """
    waiting, until = [], None

    def settle():
        found = []
        places = {}
        for part in waiting:
            places.setdefault((part.recording, part.mode), []).append(part)
        for left in places.values():
            while left:
                best = _best(left)
                for one in left:
                    if (
                        one is not best
                        and _same(best, one)
                        and (not local or all(_compatible(one, t) for t in best.tunings))
                    ):
                        best.tunings.append(one)
                taken = {id(best), *map(id, best.tunings)}
                left = [one for one in left if id(one) not in taken]
                found.append(best)
        waiting.clear()
        found.sort(key=lambda one: (one.start, one.key))
        if local:
            return sorted(_receivers(found), key=lambda one: (_first_time(one), one.key))
        return found

    for part in parts:
        if until and part.start >= until:
            yield from settle()
            until = None
        waiting.append(part)
        until = max(until or part.end, part.end)
    yield from settle()


def _first_time(part):
    """The earliest observation, independent of the recording chosen for playback."""
    return min(one.start for one in (part, *part.receivers))


def _copy(first, part):
    return (
        first.radio
        and part.radio
        and first.radio != part.radio
        and _near(first, part)
        and first.speaker == part.speaker
        and part.start - first.start <= timedelta(milliseconds=100)
        and abs(part.end - first.end) <= timedelta(milliseconds=100)
        and min(first.end, part.end) - part.start >= (first.end - first.start) * 0.9
    )


def _groups(rows, limits, gaps, grants=None, *, local=False):
    """Consume calls in UTC order. An ambiguous overlap breaks the chain."""
    active = {}

    def place(p):
        """Where its conversation is kept. A channel is known by the first tuning in it."""
        if p.route[0]:
            return p.route, None
        step = p.channel // CARRIER
        near = [
            (abs(active[key][2] - p.channel), key)
            for key in ((p.route, step + n) for n in (-1, 0, 1))
            if key in active and abs(active[key][2] - p.channel) < CARRIER
        ]
        return min(near)[1] if near else (p.route, step)

    for p in _transmissions((_part(row, grants) for row in rows), local=local):
        at = place(p)
        # The best receiver supplies playback, not the boundaries of a transmission.
        current = [p, *p.receivers]
        began = _first_time(p) if local else p.start
        while at in active:
            members, last, channel = active[at]
            gap = (began - max(other.end for other in last)).total_seconds()
            if not local and gap < 0 and all(_copy(other, p) for other in last):
                last.append(p)
                best = max(last, key=lambda c: c.quality)
                for item in last:
                    item.copy_of = None if item is best else best.call
                members.append(p)
                break
            # Measure before splitting. A recording boundary can hide activity.
            if gap > 0 and any(
                other.recording == reading.recording and _near(other, reading)
                for other in last
                for reading in current
            ):
                bucket = min(121, math.ceil(gap * 2))
                gaps[p.mode, p.reason, bucket] += 1
            if 0 <= gap <= limits.get(p.mode, 4):
                p.gap = gap
                members.append(p)
                active[at] = members, current, channel
                break
            yield _all(members)
            del active[at]
            at = place(p)  # another may be near, or the next one starts with its own tuning
        else:
            active[at] = [p], current, p.channel
    for members, _, _ in active.values():
        yield _all(members)


def _all(members):
    """The calls of a conversation with their other tunings, in UTC order."""
    for part in members:
        for one in part.tunings:
            one.copy_of, one.gap = part.copy_of or part.call, part.gap
    return sorted(
        chain(members, *(part.tunings for part in members)), key=lambda one: (one.start, one.key)
    )


_SQLITE = """SELECT c.id,c.event_key,c.utc,c.frequency_hz,c.protocol,c.slot,c.seconds,
 c.source,c.destination,o.available,json_remove(c.fields,'$.file','$.mp3','$.encrypted','$.status'),
 r.radio,o.encrypted,c.recording FROM calls c JOIN call_observations o ON o.call=c.id
 JOIN recordings r ON r.id=c.recording WHERE coalesce(c.status,'')!='failed'
 ORDER BY c.utc,c.event_key"""
# Browser feeds are read models, not listen stores. They only rebuild membership.
_FEED = """SELECT c.id,c.event_key,c.utc,c.frequency_hz,c.protocol,c.slot,c.seconds,
 c.source,c.destination,c.mp3,c.fields,r.radio,c.encrypted,c.recording FROM calls c
 JOIN recordings r ON r.id=c.recording WHERE coalesce(c.status,'')!='failed'
 ORDER BY c.utc,c.event_key"""
_POSTGRES = """SELECT e.id,e.event_key,e.t,e.freq_hz,p.name,c.slot,c.audio_seconds,
 e.fields->>'source',e.fields->>'destination',c.observed_available,
 e.fields-ARRAY['file','mp3','encrypted','status'],r.radio,c.observed_encrypted,e.recording_id
 FROM call c JOIN event e ON e.id=c.event_id JOIN recording r ON r.id=e.recording_id
 JOIN protocol p ON p.id=e.protocol_id WHERE c.historical_reason IS NULL AND c.status!='failed'
 AND e.kind='call' ORDER BY e.t,e.event_key"""


class _ReplicaLayoutError(ValueError):
    """A safe reload instruction from the schema check, not a database diagnostic."""


def _refresh_recordings(db, recordings):
    """Republish affected recordings once, even when a group spans several batches."""
    if not recordings:
        return
    db.execute(
        "UPDATE batch SET copied=clock_timestamp() WHERE recording_id=ANY(%s::bigint[])",
        (sorted(recordings),),
    )
    if db.execute("SELECT to_regclass('radio.recording_activity')").fetchone()[0] is not None:
        from airsweeper.harvest import evidence

        for rid in sorted(recordings):
            evidence._summarise(db, rid)


def _replica_decisions(cur, members, decisions, changed):
    """Replace the batch's decisions. Publication can only withdraw, never restore."""
    calls = [row[2] for row in members]
    cur.execute(
        """UPDATE call c SET restricted=d.restricted
        FROM unnest(%s::bigint[],%s::boolean[]) AS d(id,restricted)
        WHERE c.event_id=d.id AND c.historical_reason IS NULL AND c.restricted<>d.restricted""",
        (calls, decisions),
    )
    withheld = [call for call, restricted in zip(calls, decisions, strict=True) if restricted]
    if withheld:
        cur.execute(
            """WITH marked AS (
                SELECT event_id FROM call WHERE event_id=ANY(%s::bigint[]) AND historical_reason IS NULL
            ), published AS (
                UPDATE event e SET encrypted=true,
                    fields=(e.fields-ARRAY['file','mp3']) || '{"encrypted":true,"status":"encrypted-skip"}'::jsonb
                FROM marked m WHERE e.id=m.event_id AND e.kind='call' AND NOT e.encrypted
                RETURNING e.recording_id
            ), touched AS (
              UPDATE call c SET mp3=NULL,
                status=CASE WHEN c.observed_encrypted THEN c.status ELSE 'encrypted-skip' END
              FROM marked m WHERE c.event_id=m.event_id
                AND (c.mp3 IS NOT NULL OR (NOT c.observed_encrypted AND c.status<>'encrypted-skip'))
            ) SELECT DISTINCT recording_id FROM published""",
            (withheld,),
        )
        changed.update(rid for (rid,) in cur.fetchall())


def rebuild(db, *, replica=False, overrides=(), grants=None):
    """Replace derived rows within the writer transaction after a completed run."""
    job = telemetry.start(parent=diagnostics.token(), kind="worker")
    began = time.monotonic()
    job.phase("write")
    try:
        with job.reader("conversations"):
            counts = _rebuild(db, replica, overrides, grants)
    except BaseException as exc:
        job.finish(error=exc)
        raise
    groups = sum(v for k, v in counts.items() if k not in ("copies", "calls"))
    job.stage(
        "write", time.monotonic() - began, decoder="conversations", version=VERSION, results=groups
    )
    job.outcome("conversations", groups)
    job.rows(counts["calls"])
    job.finish()
    return counts


def _create_members(db, replica):
    target = "call(event_id)" if replica else "calls(id)"
    copy_action = "CASCADE" if replica else "SET NULL"
    db.execute(f"""CREATE TABLE IF NOT EXISTS conversation_members(
      conversation TEXT REFERENCES conversations ON DELETE CASCADE,
      ordinal INTEGER NOT NULL, call BIGINT PRIMARY KEY REFERENCES {target} ON DELETE CASCADE,
      copy_of BIGINT REFERENCES {target} ON DELETE {copy_action}, speaker TEXT, gap_seconds DOUBLE PRECISION,
      UNIQUE(conversation,ordinal))""")
    if not replica:
        db.execute(
            "CREATE INDEX IF NOT EXISTS conversation_member_copy ON conversation_members(copy_of)"
        )


def upgrade_members(db: sqlite3.Connection) -> None:
    """Replace the local copy constraint under the writer's open lock, before any call deletion."""
    # Dropping the old table with foreign keys on would erase the speaker rows.
    # Keep their reference to the original name, and roll back the whole swap on error.
    db.execute("PRAGMA foreign_keys=OFF")
    try:
        with db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("CREATE TEMP TABLE saved_members AS SELECT * FROM main.conversation_members")
            db.execute("DROP TABLE main.conversation_members")
            _create_members(db, False)
            db.execute("INSERT INTO main.conversation_members SELECT * FROM temp.saved_members")
            db.execute("DROP TABLE temp.saved_members")
            if db.execute("PRAGMA foreign_key_check(conversation_members)").fetchone():
                raise sqlite3.IntegrityError("invalid conversation membership")
    finally:
        db.execute("PRAGMA foreign_keys=ON")


def _rebuild(db, replica, overrides, grants):
    if not replica and not db.in_transaction:
        db.execute("BEGIN IMMEDIATE")
    local = (
        not replica
        and not db.execute(
            "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='feed'"
        ).fetchone()
    )
    if replica:
        from airsweeper.viewer import migrate

        try:
            migrate.require_call_layout(db)
        except ValueError as error:
            raise _ReplicaLayoutError(str(error)) from error
    if local:
        listen_store.require_observations(db)
        db.execute("UPDATE call_observations SET restricted=encrypted WHERE restricted!=encrypted")
    stamp = "timestamptz" if replica else "TEXT"
    db.execute(f"""CREATE TABLE IF NOT EXISTS conversations(
      id TEXT PRIMARY KEY, version INTEGER NOT NULL, reason TEXT NOT NULL,
      uncertain INTEGER NOT NULL, start_utc {stamp}, end_utc {stamp})""")
    _create_members(db, replica)
    saved_speakers = False
    if replica:
        db.execute("""CREATE INDEX IF NOT EXISTS conversation_member_copy
            ON conversation_members(copy_of) WHERE copy_of IS NOT NULL""")
        db.execute("""CREATE OR REPLACE VIEW conversation_parts AS
          SELECT g.id,g.version,g.start_utc,g.end_utc,g.reason,g.uncertain,m.ordinal,
            m.call,m.copy_of,m.speaker,m.gap_seconds,e.t,e.seconds,e.freq_hz,c.mp3
          FROM conversations g JOIN conversation_members m ON m.conversation=g.id
          JOIN event e ON e.id=m.call JOIN call c ON c.event_id=m.call""")
    else:
        saved_speakers = (
            db.execute("""SELECT 1 FROM main.sqlite_schema
            WHERE type='table' AND name='transcript_speakers'""").fetchone()
            is not None
        )
        if saved_speakers:
            # Local labels belong to a call within its conversation. Stage all columns,
            # including optional profile metadata, before replacing the memberships.
            db.execute("""CREATE TEMP TABLE saved_conversation_speakers AS
                SELECT s.* FROM main.transcript_speakers s JOIN conversation_members m
                ON m.call=s.call AND m.conversation=s.conversation""")
            # Compare against the last grouping, not calls already updated by the writer.
            db.execute("""CREATE TEMP TABLE saved_speaker_evidence(
                call INTEGER PRIMARY KEY, speaker TEXT, copy_of BIGINT)""")
            db.execute("""INSERT INTO temp.saved_speaker_evidence
                SELECT m.call,m.speaker,m.copy_of FROM temp.saved_conversation_speakers s
                JOIN conversation_members m ON m.call=s.call""")
            db.execute("DELETE FROM main.transcript_speakers")
    db.execute("DELETE FROM conversations")
    mark = "%s" if replica else "?"
    values = ",".join([mark] * 6)
    db.execute("""CREATE TABLE IF NOT EXISTS conversation_limits(
        mode TEXT PRIMARY KEY, seconds DOUBLE PRECISION NOT NULL)""")
    db.execute("""CREATE TABLE IF NOT EXISTS conversation_gaps(
        mode TEXT, reason TEXT, half_seconds INTEGER, total BIGINT, PRIMARY KEY(mode,reason,half_seconds))""")
    db.execute("DELETE FROM conversation_gaps")
    for option in overrides:
        mode, _, value = option.partition("=")
        seconds = float(value)
        if not mode or not 0 < seconds <= 60:
            raise ValueError("expected mode and pause in seconds")
        db.execute(
            f"""INSERT INTO conversation_limits VALUES ({mark},{mark})
            ON CONFLICT(mode) DO UPDATE SET seconds=excluded.seconds""",
            (mode, seconds),
        )
    limits = GAPS | dict(db.execute("SELECT mode,seconds FROM conversation_limits"))
    counts = Counter()
    gaps = Counter()
    changed = set()
    parents, members, decisions = [], [], []
    with closing(db.cursor()) as cur:

        def flush():
            if members:
                _replica_decisions(cur, members, decisions, changed)
                decisions.clear()
            # Insert parents first for the foreign key. A long group can span batches.
            for table, rows in (("conversations", parents), ("conversation_members", members)):
                if rows:
                    placeholders = ",".join([f"({values})"] * len(rows))
                    cur.execute(
                        f"INSERT INTO {table} VALUES {placeholders}",
                        tuple(chain.from_iterable(rows)),
                    )
                    rows.clear()

        query = _POSTGRES if replica else _SQLITE if local else _FEED
        withheld = []
        for group in _groups(db.execute(query), limits, gaps, grants, local=local or replica):
            if local:
                withheld.extend((p.call,) for p in group if p.restricted and not p.clues[0])
            if grants:
                grants.emit(group)
            first = group[0]
            end = max(p.end for p in group)
            parent = (
                first.key,
                VERSION,
                first.reason,
                int(first.reason != "call identifier"),
                first.start.isoformat(),
                end.isoformat(),
            )
            parts = (
                (first.key, i, p.call, p.copy_of, p.speaker, p.gap) for i, p in enumerate(group)
            )
            if replica:
                parents.append(parent)
                for part, reading in zip(parts, group, strict=True):
                    members.append(part)
                    decisions.append(reading.restricted)
                    if len(members) == _REPLICA_BATCH_ROWS:
                        flush()
            else:
                cur.execute(f"INSERT INTO conversations VALUES ({values})", parent)
                cur.executemany(f"INSERT INTO conversation_members VALUES ({values})", list(parts))
            counts[first.reason] += 1
            counts["copies"] += sum(p.copy_of is not None for p in group)
            counts["calls"] += len(group)
        if replica:
            flush()
            _refresh_recordings(db, changed)
        elif withheld:
            # Finish the input cursor before changing either of its tables.
            cur.executemany("UPDATE call_observations SET restricted=1 WHERE call=?", withheld)
            db.execute(
                listen_store.WITHHOLD
                + """ WHERE id IN (
                SELECT call FROM call_observations WHERE restricted AND NOT encrypted)
                AND (NOT encrypted OR mp3 IS NOT NULL)"""
            )
        cur.executemany(
            f"INSERT INTO conversation_gaps VALUES ({','.join([mark] * 4)})",
            [(*key, n) for key, n in gaps.items()],
        )
    if saved_speakers:
        # Never carry a speaker number into a different conversation's namespace.
        db.execute("""INSERT INTO main.transcript_speakers
            SELECT s.* FROM temp.saved_conversation_speakers s JOIN conversation_members m
                ON m.call=s.call AND m.conversation=s.conversation
            JOIN temp.saved_speaker_evidence e ON e.call=m.call
                AND e.speaker IS m.speaker AND e.copy_of IS m.copy_of
            JOIN calls c ON c.id=m.call AND NOT c.encrypted""")
        db.execute("DROP TABLE temp.saved_speaker_evidence")
        db.execute("DROP TABLE temp.saved_conversation_speakers")
    return counts


def _search(db, words):
    text = "NULL"
    join = where = ""
    speaker = "m.speaker"
    if db.execute("SELECT 1 FROM sqlite_schema WHERE name='transcript_speakers'").fetchone():
        join = "LEFT JOIN transcript_speakers s ON s.conversation=g.id AND s.call=m.call"
        speaker = "coalesce(s.label,m.speaker)"
    if words is not None:
        text = """CASE WHEN c.encrypted THEN NULL
            WHEN t.text IS NOT NULL AND c.seconds<=? THEN ? ELSE t.text END"""
        docs = (
            "automatic_document"
            if db.execute("SELECT 1 FROM sqlite_schema WHERE name='automatic_document'").fetchone()
            else "transcript_document"
        )
        join += f" LEFT JOIN {docs} t ON t.call=c.id"
        where = f"""WHERE g.id IN (SELECT x.conversation FROM conversation_members x
          JOIN {docs} d ON d.call=x.call JOIN calls part ON part.id=x.call
          WHERE NOT part.encrypted AND (part.seconds IS NULL OR part.seconds>?)
          AND instr(lower(d.text),lower(?))>0)"""
    return db.execute(
        f"""SELECT g.id,g.version,g.start_utc,g.end_utc,g.reason,g.uncertain,m.ordinal,
      m.call,c.event_key,{speaker} AS speaker,m.copy_of,m.gap_seconds,c.utc,c.seconds,c.frequency_hz,c.protocol,{text} AS text
      FROM conversations g JOIN conversation_members m ON m.conversation=g.id
      JOIN calls c ON c.id=m.call {join} {where}
      ORDER BY g.start_utc,g.id,m.ordinal""",
        () if words is None else (SHORT_SECONDS, SHORT_WARNING, SHORT_SECONDS, words),
    )


def _vote(db, key, output):
    from airsweeper.listen import frames

    rows = db.execute(
        """SELECT c.mp3,c.utc,r.radio,m.copy_of FROM calls parent
        JOIN conversation_members m ON m.copy_of=parent.id OR m.call=parent.id
        JOIN calls c ON c.id=m.call JOIN recordings r ON r.id=c.recording
        WHERE parent.event_key=? AND c.protocol=parent.protocol AND c.slot IS parent.slot
        AND c.encrypted=0 AND json_extract(c.fields,'$.encrypted')=0 AND c.mp3 IS NOT NULL
        AND r.radio IS NOT NULL AND r.radio!='' AND (m.copy_of IS NULL OR m.copy_of=parent.id)
        ORDER BY m.copy_of IS NOT NULL,m.ordinal""",
        (key,),
    )
    primary = rows.fetchone()
    if not primary or primary[3] is not None:
        raise ValueError("expected a clear primary call")
    path, stamp, receiver, _ = primary
    start = datetime.fromisoformat(stamp)
    copies = (
        (
            round((datetime.fromisoformat(utc) - start).total_seconds() * 8000),
            frames.read(Path(file)),
        )
        for file, utc, radio, _ in rows
        if radio != receiver
    )
    data = frames.vote(frames.read(Path(path)), copies)
    with os.fdopen(os.open(output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as stream:
        stream.write(data)


def _render(db, key, output):
    # Test the whole transmission before filtering playable rows. A primary
    # chosen from original observations can now have no published file.
    rows = db.execute(
        """WITH parts AS (
            SELECT m.call,m.copy_of,m.ordinal,coalesce(m.copy_of,m.call) AS root,
                   min(o.encrypted IS 0 AND o.restricted IS 0) OVER transmission AS clear,
                   max(m.copy_of IS NULL) OVER transmission AS has_primary
            FROM conversation_members m LEFT JOIN call_observations o ON o.call=m.call
            WHERE m.conversation=?
            WINDOW transmission AS (PARTITION BY coalesce(m.copy_of,m.call))
        ), playable AS (
            SELECT c.mp3,c.utc,c.seconds,p.ordinal,
                   row_number() OVER (PARTITION BY p.root ORDER BY p.copy_of IS NOT NULL,p.ordinal) AS choice
            FROM parts p JOIN calls c ON c.id=p.call
            WHERE p.clear AND p.has_primary AND c.encrypted=0 AND c.mp3 IS NOT NULL
              AND (p.copy_of IS NULL OR (c.status='audio' AND json_extract(c.fields,'$.encrypted')=0))
        ) SELECT mp3,utc,seconds FROM playable WHERE choice=1 ORDER BY ordinal""",
        (key,),
    )
    render_parts(rows, output)


def render_parts(rows, output):
    """Join ordered (local file, UTC, duration) rows and shorten long pauses."""
    end = None
    ffmpeg = ["ffmpeg", "-nostdin", "-loglevel", "error", "-xerror", "-threads", "1"]
    pcm = ["-ar", "16000", "-ac", "1", "-f", "s16le"]
    with tempfile.TemporaryFile() as audio:
        for file, utc, seconds in rows:
            start = datetime.fromisoformat(utc)
            if end is not None:
                gap = min(1, max(0, (start - end).total_seconds()))
                audio.write(bytes(2 * round(16000 * gap)))
                audio.flush()
            diagnostics.run_program(
                [*ffmpeg, "-f", "mp3", "-i", file, *pcm, "pipe:1"],
                stdout=audio,
                stderr=subprocess.PIPE,
                check=True,
                timeout=180,
            )
            end = start + timedelta(seconds=seconds or 0)
        if not audio.tell():
            raise ValueError("no playable parts")
        audio.seek(0)
        with tempfile.NamedTemporaryFile(dir=output.parent) as encoded:
            diagnostics.run_program(
                [*ffmpeg, *pcm, "-i", "pipe:0", "-c:a", "libmp3lame", "-f", "mp3", "pipe:1"],
                stdin=audio,
                stdout=encoded,
                stderr=subprocess.PIPE,
                check=True,
                timeout=300,
            )
            os.link(encoded.name, output)


def command(argv):
    """Rebuild either store or query and render an existing local conversation."""
    parser = argparse.ArgumentParser(prog="airsweeper listen conversations")
    store = parser.add_mutually_exclusive_group(required=True)
    store.add_argument("--database", type=Path)
    store.add_argument("--dsn-file", type=Path, help="rebuild on the search copy after sync")
    action = parser.add_mutually_exclusive_group()
    action.add_argument(
        "--gap",
        action="append",
        metavar="MODE=SECONDS",
        help="save a pause limit and regroup this store (repeatable)",
    )
    action.add_argument("--gaps", action="store_true", help="show measured pause counts")
    action.add_argument(
        "--trunk-map",
        type=Path,
        help="regroup local calls using a JSON channel map and write the inferred links",
    )
    action.add_argument("--list", action="store_true", help="list all members in order")
    action.add_argument("--words", help="find a phrase in local transcripts")
    action.add_argument("--play", metavar="ID", help="render one conversation")
    action.add_argument(
        "--vote", metavar="EVENT_KEY", help="write voted clear voice records for a primary call"
    )
    parser.add_argument("--output", type=Path)
    args = parser.parse_args(argv)
    query = args.list or args.words is not None or args.play is not None or args.vote is not None
    export = query or args.trunk_map is not None
    if export != bool(args.output) or (export and args.dsn_file):
        parser.error("exports require a local database and output path")
    try:
        with diagnostics.command("conversations"):
            return _run(args, query)
    except (listen_store.MissingObservations, _ReplicaLayoutError) as error:
        parser.error(str(error))
    except (OSError, ValueError, subprocess.SubprocessError, sqlite3.Error) as error:
        parser.error(f"conversation operation failed ({type(error).__name__})")


def _histogram(db):
    limits = GAPS | dict(db.execute("SELECT mode,seconds FROM conversation_limits"))
    for mode, reason, bucket, total in db.execute(
        "SELECT * FROM conversation_gaps ORDER BY mode,reason,half_seconds"
    ):
        print(
            json.dumps(
                {
                    "mode": mode,
                    "reason": reason,
                    "through_s": bucket / 2 if bucket <= 120 else None,
                    "count": total,
                    "limit_s": limits.get(mode, 4),
                }
            )
        )
    return 0


def _run(args, query):
    from airsweeper import listen_search

    if args.dsn_file:
        pg = importlib.import_module("psycopg")
        try:
            with pg.connect(listen_search.private(args.dsn_file), connect_timeout=12) as db:
                db.execute("SET LOCAL search_path=radio,public")
                db.execute("SELECT pg_advisory_xact_lock(119323301)")
                if args.gaps:
                    return _histogram(db)
                counts = rebuild(db, replica=True, overrides=args.gap or ())
        except pg.Error as error:
            raise ValueError("search copy unavailable") from error
    else:
        if not args.database.is_file():
            raise ValueError("listen database missing")
        query = query or args.gaps
        with closing(listen_store._open(args.database, read_only=query)) as db, db:
            db.execute("BEGIN" if query else "BEGIN IMMEDIATE")
            if args.gaps:
                return _histogram(db)
            if args.vote is not None:
                _vote(db, args.vote, args.output)
                return 0
            if args.play is not None:
                _render(db, args.play, args.output)
                return 0
            if args.list or args.words is not None:
                rows = _search(db, args.words)
                with os.fdopen(
                    os.open(args.output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w"
                ) as stream:
                    for row in rows:
                        print(json.dumps(dict(row)), file=stream)
                return 0
            if args.trunk_map:
                from airsweeper.listen_trunk import Grants, read_plans

                plans = read_plans(args.trunk_map)
                with os.fdopen(
                    os.open(args.output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w"
                ) as stream:
                    counts = rebuild(db, grants=Grants(db, plans, stream))
            else:
                counts = rebuild(db, overrides=args.gap or ())
    print(json.dumps(counts, sort_keys=True))
    return 0
