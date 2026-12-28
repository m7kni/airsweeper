"""Correct stored readings of an encrypted call, or confirm clear DMR copies with --clear.

Results from before that rule hold such a call as clear, with its audio. They are sealed, so the
correction is made in the search database only. It says what it would change unless --apply is
given. Only a clear confirmation can be undone. Original recordings stay in place.
"""

from __future__ import annotations

import argparse
import os
import sys
from collections import defaultdict
from pathlib import Path
from uuid import UUID

from . import cluster, copies, evidence, replica
from .leases import PlanError

# Each row identifies a legacy operator decision across later loads. The trigger
# marks the call again when its recording is loaded again, also by an older release. Its name comes
# before "transcript_call", which must see the mark: triggers run in the order of their names.
SCHEMA = """
CREATE TABLE encrypted_copy (
  recording uuid NOT NULL, event_key text NOT NULL,
  status text NOT NULL, mp3 text, encrypted boolean NOT NULL,
  marked timestamptz NOT NULL DEFAULT now(), PRIMARY KEY(recording,event_key));
CREATE FUNCTION encrypted_copy_mark(calls bigint[]) RETURNS void LANGUAGE sql SET search_path=radio,public AS $$
  WITH kept AS (UPDATE encrypted_copy m SET status=c.status,mp3=c.mp3,encrypted=e.encrypted
    FROM call c JOIN event e ON e.id=c.event_id JOIN recording r ON r.id=e.recording_id
    WHERE c.event_id=ANY(calls) AND m.recording=r.uid AND m.event_key=e.event_key RETURNING e.id),
  marked AS (UPDATE event SET encrypted=true FROM kept WHERE event.id=kept.id)
  UPDATE call SET status='encrypted-skip',mp3=NULL FROM kept WHERE call.event_id=kept.id
$$;
CREATE FUNCTION encrypted_copy_call() RETURNS trigger LANGUAGE plpgsql SET search_path=radio,public AS $$
BEGIN
  PERFORM encrypted_copy_mark(ARRAY(SELECT event_id FROM arrived));
  RETURN NULL;
END $$;
CREATE TRIGGER encrypted_copy AFTER INSERT ON call REFERENCING NEW TABLE AS arrived
  FOR EACH STATEMENT EXECUTE FUNCTION encrypted_copy_call();
"""
# A call that has a mark already counts as it was loaded.
READINGS = """SELECT e.id,e.event_key,{loaded},p.name,e.freq_hz,
  coalesce(e.sample_start::float8/r.rate,extract(epoch FROM e.t-r.start)),
  coalesce((e.fields->>'seconds')::float8,e.seconds,c.audio_seconds,0),nullif(c.slot,0),
  coalesce(e.fields->>'source',''),coalesce(e.fields->>'destination',''),e.fields->>'time_basis',
  (e.fields->>'headers')::int,(e.fields->>'burst')::boolean,(e.fields->>'previous_part_sample')::float8/r.rate,
  c.mp3 IS NOT NULL,e.encrypted,c.colour,e.fields->'group',e.fields->>'privacy_evidence',
  e.fields->'encrypted'='null'::jsonb AND NOT e.fields ? 'privacy_evidence',
  e.fields ? '_receiver_available'
  FROM event e JOIN call c ON c.event_id=e.id JOIN recording r ON r.id=e.recording_id
  JOIN protocol p ON p.id=e.protocol_id {marks} WHERE r.uid=%s AND e.kind='call' ORDER BY e.id"""


def _there(pg):
    return pg.execute("SELECT to_regclass('radio.encrypted_copy')").fetchone()[0] is not None


def _found(pg, recording):
    """The calls of a recording that need a mark: id, key, seconds and whether there is audio."""
    marks = "LEFT JOIN encrypted_copy m ON m.recording=r.uid AND m.event_key=e.event_key"
    there = _there(pg)
    query = READINGS.format(
        loaded="coalesce(m.encrypted,e.encrypted)" if there else "e.encrypted",
        marks=marks if there else "",
    )
    rows = pg.execute(query, (recording,)).fetchall()
    places = copies.twins(copies.Reading(False if row[20] else row[2], *row[3:14]) for row in rows)
    receivers = _receiver_marks(pg, recording)
    return [
        (row[0], row[1], row[6], row[14])
        for n, row in enumerate(rows)
        if (n in places or row[0] in receivers) and not row[15]
    ]


def _receiver_marks(pg, recording):
    """Use the local conversation rule on the UTC clock, before any corrections."""
    from airsweeper import listen_conversations as conversations

    ledger = pg.execute("SELECT to_regclass('radio.encrypted_copy')").fetchone()[0]
    marks = "LEFT JOIN encrypted_copy m ON m.recording=r.uid AND m.event_key=e.event_key"
    # Only a reading originally stored as unmarked can be projected. Retain
    # its original availability bit so later batches choose the same tuning.
    available = "coalesce(e.fields->'_receiver_available'='true'::jsonb,c.mp3 IS NOT NULL)"
    observed = "CASE WHEN e.fields ? '_receiver_available' THEN false ELSE e.encrypted END"
    if ledger:
        available = f"CASE WHEN m.recording IS NULL THEN {available} ELSE m.mp3 IS NOT NULL END"
        observed = f"coalesce(m.encrypted,{observed})"
    # Receiver groups form in UTC order, but the best tuning of a transmission
    # can be later. Follow both kinds of neighbour, expanding each event once.
    rows = pg.execute(
        f"""WITH RECURSIVE target AS (SELECT id FROM recording WHERE uid=%s), nearby AS (
          SELECT other.id
          FROM target JOIN event own ON own.recording_id=target.id
          JOIN event other ON other.protocol_id=own.protocol_id AND other.kind='call'
            AND other.t BETWEEN own.t-interval '100 ms' AND own.t+interval '100 ms'
            AND abs(other.freq_hz-own.freq_hz)<{copies.CARRIER}
          WHERE own.kind='call'
          UNION
          SELECT neighbour.id FROM nearby JOIN event n USING(id) JOIN call nc ON nc.event_id=n.id
          CROSS JOIN LATERAL (
            SELECT peer.id FROM event peer
            WHERE peer.protocol_id=n.protocol_id AND peer.kind='call'
              AND peer.t BETWEEN n.t-interval '100 ms' AND n.t+interval '100 ms'
              AND abs(peer.freq_hz-n.freq_hz)<{copies.CARRIER}
            UNION ALL
            SELECT sibling.id FROM event sibling JOIN call sc ON sc.event_id=sibling.id
            WHERE n.recording_id<>(SELECT id FROM target)
              AND sibling.recording_id=n.recording_id AND sibling.protocol_id=n.protocol_id
              AND sibling.kind='call' AND sc.status!='failed'
              AND abs(sibling.freq_hz-n.freq_hz)<{copies.CARRIER}
              AND sibling.t < n.t + coalesce(nc.audio_seconds,n.seconds)*interval '1 second'
              AND n.t < sibling.t + coalesce(sc.audio_seconds,sibling.seconds)*interval '1 second'
          ) neighbour)
        SELECT e.id,e.event_key,e.t,e.freq_hz,p.name,c.slot,coalesce(c.audio_seconds,e.seconds),
          e.fields->>'source',e.fields->>'destination',
          {available},e.fields,r.radio,{observed},e.recording_id
        FROM nearby JOIN event e USING(id) JOIN call c ON c.event_id=e.id
          JOIN recording r ON r.id=e.recording_id JOIN protocol p ON p.id=e.protocol_id
          {marks if ledger else ""} WHERE c.status!='failed' ORDER BY e.t,e.event_key""",
        (recording,),
    )
    found = set()
    for group in conversations._transmissions(map(conversations._part, rows), local=True):
        if len(group) > 1 and any(part.clues[0] for part in group):
            for part in group:
                found.add(part.call)
                found.update(tuning.call for tuning in part.tunings)
    return found


def publish(pg, rid):
    """Settle both sides of a receiver match in the incoming batch transaction.

    Replacing a different receiver cannot reverse this decision. A new observation
    of the affected copy itself starts afresh and must pass the same checks.
    """
    if not pg.execute("SELECT EXISTS(SELECT FROM pg_temp.ready WHERE kind='call')").fetchone()[0]:
        return set()
    # Only the writer supplies the availability bit. Read the effective flag
    # after any legacy operator decision has been reapplied by the database.
    pg.execute("""UPDATE call c SET mp3=NULL,status='encrypted-skip'
        FROM pg_temp.ready a JOIN event e ON e.id=a.eid
        WHERE c.event_id=e.id AND a.kind='call' AND e.encrypted AND c.mp3 IS NOT NULL""")
    pg.execute("""UPDATE event e SET fields=CASE WHEN e.encrypted
        THEN e.fields-'file'-'mp3'-'_receiver_available' ELSE e.fields-'_receiver_available' END
        FROM pg_temp.ready a WHERE e.id=a.eid AND a.kind='call'
          AND (e.fields ? '_receiver_available' OR (e.encrypted AND e.fields ?| ARRAY['file','mp3']))""")
    if pg.execute("SELECT to_regclass('radio.encrypted_copy')").fetchone()[0]:
        pg.execute(
            """UPDATE encrypted_copy m SET mp3=NULL FROM recording r
            WHERE r.id=%s AND m.recording=r.uid AND m.mp3 IS NOT NULL""",
            (rid,),
        )
    target = pg.execute(
        f"""SELECT r.uid FROM recording r WHERE r.id=%s AND EXISTS(
        SELECT FROM event own JOIN event other ON other.protocol_id=own.protocol_id
          AND other.t BETWEEN own.t-interval '100 ms' AND own.t+interval '100 ms'
          AND abs(other.freq_hz-own.freq_hz)<{copies.CARRIER}
        WHERE own.recording_id=r.id AND other.recording_id<>r.id
          AND own.kind='call' AND other.kind='call')""",
        (rid,),
    ).fetchone()
    if not target:
        return set()
    ids = _receiver_marks(pg, target[0])
    if not ids:
        return set()
    changed = pg.execute(
        """WITH marked AS (
        UPDATE event e SET encrypted=true,fields=(coalesce(e.fields,'{}')-'file'-'mp3') ||
          jsonb_build_object('_receiver_available',c.mp3 IS NOT NULL,'encrypted',true,'status','encrypted-skip')
        FROM call c WHERE c.event_id=e.id AND e.id=ANY(%s::bigint[]) AND NOT e.encrypted
        RETURNING e.id,e.recording_id)
        UPDATE call c SET status='encrypted-skip',mp3=NULL FROM marked m
        WHERE c.event_id=m.id RETURNING m.recording_id""",
        (sorted(ids),),
    ).fetchall()
    affected = {recording for (recording,) in changed}
    if affected:
        pg.execute(
            "UPDATE batch SET copied=clock_timestamp() WHERE recording_id=ANY(%s::int[])",
            (sorted(affected),),
        )
    return affected


def _clear(pg, recording, undo):
    # The database flag is an encryption veto. False includes unknown, so
    # only the reader's explicit JSON false is evidence for another copy.
    query = READINGS.format(
        loaded="CASE WHEN e.encrypted OR c.status='encrypted-skip' "
        "OR e.fields->'encrypted'='true'::jsonb THEN true "
        "WHEN e.fields->'encrypted'='false'::jsonb THEN false END",
        marks="AND p.name='dmr'",
    )
    rows = pg.execute(query, (recording,)).fetchall()
    readings = [copies.Reading(*row[2:14], *row[16:19]) for row in rows]
    if undo:
        places = {i for i, one in enumerate(readings) if one.evidence == "stored clear copy"}
    else:
        receivers = _receiver_marks(pg, recording)
        blocked = copies.twins(readings) | {i for i, row in enumerate(rows) if row[0] in receivers}
        places = copies.clear_copies(readings, blocked)
    return [
        (row[0], row[1], row[6], row[14])
        for i, row in enumerate(rows)
        if i in places and (undo or row[19])
    ]


def _set_clear(pg, calls, undo):
    # Restore only the explicit null that this command replaced. The veto,
    # call, transcripts, audio and hourly counts do not change.
    pg.execute(
        """UPDATE event SET fields=(fields-'privacy_evidence') || %s::jsonb
        WHERE id=ANY(%s::bigint[])""",
        (
            '{"encrypted":null}'
            if undo
            else '{"encrypted":false,"privacy_evidence":"stored clear copy"}',
            [call for call, *_ in calls],
        ),
    )


def _changed(pg, recording, clear):
    """The counts by hour, and what tells the viewer that a recording has new contents."""
    for (rid,) in pg.execute("SELECT id FROM recording WHERE uid=%s", (recording,)).fetchall():
        if not clear:
            evidence._counts(pg, rid)
        pg.execute("UPDATE batch SET copied=clock_timestamp() WHERE recording_id=%s", (rid,))


def _mark(pg, recording, calls):
    pg.execute(
        """INSERT INTO encrypted_copy(recording,event_key,status,encrypted)
        SELECT %s,unnest(%s::text[]),'',false""",
        (recording, [key for _, key, *_ in calls]),
    )
    pg.execute("SELECT encrypted_copy_mark(%s::bigint[])", ([call for call, *_ in calls],))
    pg.execute("UPDATE encrypted_copy SET mp3=NULL WHERE recording=%s", (recording,))
    pg.execute(
        """UPDATE event SET fields=fields-'file'-'mp3' WHERE id=ANY(%s::bigint[])""",
        ([call for call, *_ in calls],),
    )


def correct(pg, *, apply=False, undo=False, recording=None, clear=False):
    """Return the calls to change, or that were changed, by recording. Each one commits alone."""
    pg.execute("SET search_path=radio,public")
    if not pg.execute("SELECT to_regclass('radio.harvest_source')").fetchone()[0]:
        raise PlanError("this is not a search database of the shared harvest")
    if apply and not clear:
        replica.initialise(pg)
    done = {}
    if apply and not undo and not clear:
        with pg.transaction():
            pg.execute("SELECT pg_advisory_xact_lock(119323301)")
            if not _there(pg):
                pg.execute("SET LOCAL lock_timeout='10s'")  # do not queue others behind us
                pg.execute(SCHEMA, prepare=False)
    source = f"""SELECT r.uid FROM recording r WHERE EXISTS(SELECT FROM event e
          WHERE e.recording_id=r.id AND e.kind='call' AND e.encrypted)
          UNION SELECT DISTINCT r.uid FROM event flagged JOIN event e
            ON e.t BETWEEN flagged.t-interval '100 ms' AND flagged.t+interval '100 ms'
            AND e.protocol_id=flagged.protocol_id AND e.recording_id<>flagged.recording_id
            AND abs(e.freq_hz-flagged.freq_hz)<{copies.CARRIER}
          JOIN recording r ON r.id=e.recording_id
          WHERE flagged.kind='call' AND flagged.encrypted AND e.kind='call' AND NOT e.encrypted"""
    if undo and not clear:
        raise PlanError("only a clear confirmation can be undone")
    if clear:
        source = """SELECT DISTINCT r.uid FROM event e JOIN recording r ON r.id=e.recording_id
          JOIN protocol p ON p.id=e.protocol_id WHERE e.kind='call' AND p.name='dmr'"""
    targets = (
        pg.execute("SELECT uid FROM recording WHERE uid=%s", (recording,))
        if recording is not None and not undo and not clear
        else pg.execute(f"SELECT * FROM ({source}) s(uid) ORDER BY uid")
    )
    for (uid,) in targets.fetchall():
        if recording not in (None, uid):
            continue
        with pg.transaction():
            if apply:  # a load of this recording is either finished or not begun
                pg.execute("SELECT pg_advisory_xact_lock(119323301)")
            calls = _clear(pg, uid, undo) if clear else _found(pg, uid)
            if not calls:
                continue
            done[uid] = calls
            if apply:
                if clear:
                    _set_clear(pg, calls, undo)
                else:
                    _mark(pg, uid, calls)
                _changed(pg, uid, clear)
    return done


def command(argv=None):
    parser = argparse.ArgumentParser(
        prog="python -m airsweeper.harvest.mark_copies", description=__doc__
    )
    parser.add_argument("settings", type=Path, help="Path to the node settings JSON file.")
    parser.add_argument("--apply", action="store_true", help="Make the change. Otherwise list it.")
    parser.add_argument(
        "--undo", action="store_true", help="Remove confirmations made with --clear only."
    )
    parser.add_argument(
        "--clear", action="store_true", help="Only confirm unknown DMR copies as clear."
    )
    parser.add_argument("--recording", type=UUID, help="Only this recording, by its uid.")
    args = parser.parse_args(argv)
    cfg = cluster.settings(args.settings)
    with cluster.connect(cfg) as pg:
        if not args.apply:
            pg.execute("SET default_transaction_read_only=on")
        done = correct(
            pg, apply=args.apply, undo=args.undo, recording=args.recording, clear=args.clear
        )
        if args.apply and done and not args.clear:
            replica.refresh(pg, None)  # call groups hold the audio and the state of their calls
    totals = defaultdict(float)
    for uid, calls in done.items():
        audio = sum(bool(call[3]) for call in calls)
        seconds = sum(call[2] for call in calls)
        print("recording", uid, "calls", len(calls), "with audio", audio, "seconds", round(seconds))
        for name, n in (("calls", len(calls)), ("audio", audio), ("seconds", seconds)):
            totals[name] += n
    print(
        *("undone" if args.undo else "marked",) if args.apply else ("dry run:",),
        *("recordings", len(done), "calls", int(totals["calls"])),
        *("with audio", int(totals["audio"]), "seconds", round(totals["seconds"])),
    )


if __name__ == "__main__":
    os.umask(0o077)
    try:
        command()
    except PlanError as error:
        sys.exit(str(error))
    except Exception as error:  # noqa: BLE001 - database errors can include private rows
        sys.exit("Correction failed: " + type(error).__name__)
