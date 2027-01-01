"""Group only connected stretches of the search copy, inside the loader transaction."""

import json
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta


@dataclass
class Window:
    protocol: int
    mode: str
    first: datetime
    last: datetime
    dirty: bool


def _windows(db, limits, reset):
    # A whole recording stays together: the pause histogram measures even gaps
    # longer than the grouping limit. A network route can change frequency. A
    # missing clue can also change the winning tuning before a route is known.
    # Bound the read by protocol and connected recording spans, then let the
    # ordinary grouping rule decide exact routes, copies and overlaps.
    spans = db.execute(
        """WITH spans AS (
        SELECT protocol_id,first_t,last_t,
            recordings && ARRAY(SELECT recording_id FROM regroup) AS dirty
        FROM conversation_window
        UNION ALL
        SELECT e.protocol_id,min(e.t),max(e.t+greatest(c.audio_seconds,0)*interval '1 second'),true
        FROM event e JOIN call c ON c.event_id=e.id
        WHERE (%s OR e.recording_id IN (SELECT recording_id FROM regroup)) AND c.status<>'failed'
        AND c.historical_reason IS NULL AND e.kind='call'
        GROUP BY e.protocol_id,e.recording_id)
        SELECT protocol_id,p.name,first_t,last_t,dirty FROM spans JOIN protocol p ON p.id=protocol_id
        ORDER BY protocol_id,first_t""",
        (reset,),
    )
    active = None
    for protocol, mode, first, last, dirty in spans:
        pause = timedelta(seconds=limits.get(mode, 4))
        if active and active.protocol == protocol and first <= active.last + pause:
            active.last = max(active.last, last)
            active.dirty |= dirty
        else:
            if active and active.dirty:
                yield active
            active = Window(protocol, mode, first, last, dirty or reset)
    if active and active.dirty:
        yield active


def _replace(db, window, limits, version, query, groups):
    args = window.protocol, window.first, window.last
    rows = db.execute(query, args)
    counts, gaps = Counter(), Counter()
    recordings = set()
    parents = []
    with db.cursor() as cur, cur.copy("COPY new_members FROM STDIN") as copy:
        for group in groups(rows, limits, gaps, local=True):
            first = group[0]
            parents.append(
                (
                    first.key,
                    version,
                    first.reason,
                    int(first.reason != "call identifier"),
                    first.start,
                    max(p.end for p in group),
                    window.protocol,
                )
            )
            counts[first.reason] += 1
            for i, part in enumerate(group):
                copy.write_row(
                    (first.key, i, part.call, part.copy_of, part.speaker, part.gap, part.restricted)
                )
                recordings.add(part.recording)
                counts["calls"] += 1
                counts["copies"] += int(part.copy_of is not None)
    with db.cursor() as cur, cur.copy("COPY new_groups FROM STDIN") as copy:
        for parent in parents:
            copy.write_row(parent)
    db.execute(
        """DELETE FROM conversation_window WHERE protocol_id=%s AND first_t BETWEEN %s AND %s""",
        args,
    )
    if recordings:
        db.execute(
            """INSERT INTO conversation_window VALUES (%s,%s,%s,%s,%s,%s)""",
            (
                *args,
                sorted(recordings),
                json.dumps(counts),
                json.dumps([(*k, n) for k, n in gaps.items()]),
            ),
        )
    db.execute("INSERT INTO affected VALUES (%s,%s,%s)", args)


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


def regroup(db, limits, version, query, groups):
    """Reconcile each changed window, including old ranges of removed recordings."""
    build = db.execute("SELECT version,limits FROM conversation_build").fetchone()
    reset = build != (version, limits)
    if reset or db.execute("SELECT FROM regroup LIMIT 1").fetchone() is not None:
        db.execute("""CREATE TEMP TABLE new_groups (LIKE conversations) ON COMMIT DROP;
            CREATE TEMP TABLE new_members (LIKE conversation_members, restricted boolean NOT NULL) ON COMMIT DROP;
            CREATE TEMP TABLE affected(protocol_id smallint, first_t timestamptz,last_t timestamptz) ON COMMIT DROP""")
        for window in _windows(db, limits, reset):
            _replace(db, window, limits, version, query, groups)
        # Decisions use original observations. Publishing can only withdraw audio.
        db.execute("""UPDATE call c SET restricted=(m.restricted OR EXISTS(
                SELECT FROM encrypted_copy x JOIN recording r ON r.uid=x.recording
                JOIN event e ON e.recording_id=r.id AND e.event_key=x.event_key WHERE e.id=m.call))
            FROM new_members m WHERE c.event_id=m.call AND c.historical_reason IS NULL
            AND c.restricted IS DISTINCT FROM (m.restricted OR EXISTS(
                SELECT FROM encrypted_copy x JOIN recording r ON r.uid=x.recording
                JOIN event e ON e.recording_id=r.id AND e.event_key=x.event_key WHERE e.id=m.call))""")
        # Publication follows the current group, while observed_encrypted,
        # observed_available, the source fields and the audio reference stay intact.
        changed = db.execute("""UPDATE event e SET encrypted=(c.restricted OR c.observed_encrypted)
                FROM new_members m JOIN call c ON c.event_id=m.call
                WHERE e.id=m.call AND e.kind='call' AND c.historical_reason IS NULL
                AND e.encrypted IS DISTINCT FROM (c.restricted OR c.observed_encrypted)
                RETURNING e.recording_id""")
        _refresh_recordings(db, {rid for (rid,) in changed})
        # Only write rows whose publication state really changes, so an unchanged
        # regroup does not dirty the recording and rebuild its day pages.
        db.execute("""WITH wanted AS MATERIALIZED (
                SELECT c.event_id AS call,
                    CASE
                        WHEN c.observed_encrypted THEN c.status
                        WHEN c.restricted THEN 'encrypted-skip'
                        ELSE coalesce((SELECT e.fields->>'status' FROM event e WHERE e.id=c.event_id),
                            CASE WHEN c.observed_available THEN 'audio' ELSE 'unknown' END)
                    END AS want_status,
                    CASE WHEN NOT c.observed_encrypted THEN coalesce(c.mp3,
                        (SELECT x.mp3 FROM encrypted_copy x JOIN recording r ON r.uid=x.recording
                        JOIN event e ON e.recording_id=r.id AND e.event_key=x.event_key
                        WHERE e.id=c.event_id)) ELSE c.mp3 END AS want_mp3
                FROM new_members m JOIN call c ON c.event_id=m.call
                WHERE c.historical_reason IS NULL
                AND (c.restricted OR c.status='encrypted-skip' OR c.mp3 IS NULL))
            UPDATE call c SET status=w.want_status, mp3=w.want_mp3
            FROM wanted w WHERE c.event_id=w.call
            AND (c.status IS DISTINCT FROM w.want_status OR c.mp3 IS DISTINCT FROM w.want_mp3);
            ALTER TABLE new_members DROP COLUMN restricted""")
        # Compare both sides before replacing anything. Unchanged routes in the
        # same time window keep their rows. Delete old ordinals before inserting
        # the new ones: a call may have moved to another group.
        db.execute("""CREATE TEMP TABLE changed_groups ON COMMIT DROP AS
            WITH previous AS MATERIALIZED (
                SELECT g.* FROM conversations g WHERE g.protocol_id IS NULL OR EXISTS(
                    SELECT FROM affected a WHERE a.protocol_id=g.protocol_id AND g.start_utc BETWEEN a.first_t AND a.last_t)),
            old_parts AS (SELECT m.* FROM conversation_members m JOIN previous p ON p.id=m.conversation)
            SELECT coalesce(p.id,n.id) AS id FROM previous p FULL JOIN new_groups n USING(id)
                WHERE p IS DISTINCT FROM n
            UNION SELECT conversation FROM (TABLE old_parts EXCEPT TABLE new_members) gone
            UNION SELECT conversation FROM (TABLE new_members EXCEPT TABLE old_parts) added;
            DELETE FROM conversations g USING changed_groups x WHERE g.id=x.id;
            INSERT INTO conversations SELECT n.* FROM new_groups n JOIN changed_groups x USING(id);
            INSERT INTO conversation_members SELECT m.* FROM new_members m JOIN changed_groups x ON x.id=m.conversation;
            DROP TABLE changed_groups,new_members,new_groups,affected;
            DELETE FROM conversation_gaps;
            INSERT INTO conversation_gaps SELECT entry->>0,entry->>1,(entry->>2)::int,sum((entry->>3)::bigint)
                FROM conversation_window CROSS JOIN LATERAL jsonb_array_elements(gaps) entry GROUP BY 1,2,3;
            DELETE FROM regroup""")
        if reset:
            db.execute(
                """INSERT INTO conversation_build VALUES(true,%s,%s)
                ON CONFLICT(one) DO UPDATE SET version=excluded.version,limits=excluded.limits""",
                (version, json.dumps(limits)),
            )
        db.execute("SELECT pg_notify('viewer_load','')")
    return Counter(
        dict(
            db.execute("""SELECT key,sum(value::bigint)::bigint FROM conversation_window
        CROSS JOIN LATERAL jsonb_each_text(counts) GROUP BY key""")
        )
    )
