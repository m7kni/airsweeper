"""Replay checked clear telemetry on an explicitly selected offline search copy."""

import argparse
import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import psycopg
from psycopg import sql
from psycopg.types.json import Jsonb

from airsweeper import listen_home, listen_meters, listen_search

_PROTOCOLS = ("ramses2", "wmbus", "mbus-2400", "mbus-n-b", "wize-ld1200")
_MAX_FRAMES = 1000
# The transaction-level writer lock also used by listen_search and listen_replace.
_LOADER_LOCK = 119323301
_KEY = "clear_telemetry_replay"
_METER_FIELDS = (
    "manufacturer_code",
    "medium_name",
    "device_manufacturer_code",
    "device_medium_name",
    "compact",
)
_RECORD_FIELDS = (
    "date",
    "date_time",
    "model",
    "hardware_version",
    "firmware_version",
    "software_version",
)

# Check metadata on the server before returning any bytes. Like the loader,
# a checked column cannot override a partial marker. Only explicitly clear
# values may override the default of treating an unexpected marker as barred.
_SELECT = """
    SELECT f.id, f.t, f.raw, f.fields->%s::text, f.fields,
        ARRAY(SELECT m.name FROM radio.measurement m WHERE m.event_id=f.id),
        ARRAY(SELECT m.name FROM radio.measurement m
            WHERE m.event_id=f.id AND m.party_id IS NULL),
        owner.party_id
    FROM {table} f JOIN radio.protocol p ON p.id=f.protocol_id
    LEFT JOIN LATERAL (
        SELECT CASE
            WHEN count(DISTINCT ep.party_id) FILTER
                (WHERE ep.role IN ('sender','source','device'))=1
            THEN min(ep.party_id) FILTER (WHERE ep.role IN ('sender','source','device'))
            WHEN count(DISTINCT ep.party_id) FILTER
                (WHERE ep.role IN ('sender','source','device'))=0
                AND count(*) FILTER (WHERE ep.role='address-0')=1
                AND bool_and(party.scheme='ramses2' AND party.value ~ '^[0-9a-f]{{6}}$'
                    AND party.value<>'fffffe') FILTER (WHERE ep.role='address-0')
                AND EXISTS (
                    SELECT FROM radio.event e JOIN radio.protocol proto ON proto.id=e.protocol_id
                    WHERE e.id=f.id AND proto.name='ramses2'
                )
            THEN min(ep.party_id) FILTER (WHERE ep.role='address-0')
        END AS party_id
        FROM radio.event_party ep JOIN radio.party party ON party.id=ep.party_id
        WHERE ep.event_id=f.id AND ep.role IN ('sender','source','device','address-0')
    ) owner ON true
    WHERE f.kind='frame' AND p.name=%s AND f.recording_id=%s AND f.t >= %s AND f.t < %s
        AND f.checked='passed' AND NOT f.encrypted
        AND NOT EXISTS (
            SELECT FROM (VALUES (f.fields), (f.fields->'decoded'), (f.fields->'facts')) envelope(meta)
            WHERE jsonb_typeof(meta)<>'object' OR meta ? 'partial_decode'
                OR EXISTS (
                    SELECT FROM unnest(ARRAY['metadata_only',
                        'air_interface_encryption','payload_skipped','protected_voice']) marker(key)
                    WHERE meta ? key AND meta->key <> 'false'::jsonb
                )
                OR EXISTS (
                    SELECT FROM unnest(ARRAY['protected','encrypted']) marker(key)
                    WHERE meta ? key AND meta->key <> 'false'::jsonb
                        AND NOT coalesce(meta->>'key_source' IN ('default','published')
                            OR meta->'default_key'='true'::jsonb
                            OR meta->>'protection' IN ('obfuscated','scrambled'),false)
                )
                OR EXISTS (
                    SELECT FROM unnest(ARRAY['complete','passed','payload_checked']) marker(key)
                    WHERE meta ? key AND meta->key <> 'true'::jsonb
                )
                OR (meta ? 'checked' AND meta->'checked' NOT IN ('true'::jsonb, '"passed"'::jsonb))
                OR (meta ? 'security_mode' AND meta->'security_mode' <> '0'::jsonb
                    AND NOT coalesce(meta->>'key_source' IN ('default','published')
                        OR meta->'default_key'='true'::jsonb
                        OR meta->>'protection' IN ('obfuscated','scrambled'),false))
                OR (meta ? 'certainty' AND meta->'certainty' NOT IN ('"decoded"'::jsonb, '"measured"'::jsonb))
                OR (meta ? 'payload_state' AND meta->'payload_state' <> '"complete"'::jsonb)
        )
        AND octet_length(f.raw) BETWEEN 8 AND 290
    ORDER BY f.t, f.id LIMIT %s
"""
_UPDATE = """
    UPDATE {table} f SET fields=coalesce(f.fields,'{{}}') || jsonb_build_object(%s::text,p.facts)
    FROM jsonb_to_recordset(%s) AS p(id bigint, t timestamptz, facts jsonb)
    WHERE f.kind='frame' AND f.t=p.t AND f.id=p.id AND f.fields->%s::text IS DISTINCT FROM p.facts
"""
_INSERT = """
    INSERT INTO radio.measurement AS target(event_id,party_id,t,name,value,unit)
    SELECT p.id, p.owner, p.t, m.name, m.value, m.unit
    FROM jsonb_to_recordset(%s) AS p(id bigint, t timestamptz, readings jsonb, owner bigint)
    CROSS JOIN LATERAL jsonb_to_recordset(p.readings) AS m(name text, value float8, unit text)
    ON CONFLICT(event_id,name) DO UPDATE SET party_id=excluded.party_id
        WHERE target.party_id IS NULL AND excluded.party_id IS NOT NULL
"""
_DIRTY = """
    INSERT INTO radio.dirty_recording(recording,revision)
    SELECT uid,gen_random_uuid() FROM radio.recording WHERE id=%s
    ON CONFLICT(recording) DO UPDATE SET revision=excluded.revision
"""


def _default_key(data):
    return data.get("key_source") in ("default", "published") or data.get("default_key") is True


def _weak(data):
    return _default_key(data) or data.get("protection") in ("obfuscated", "scrambled")


def _stored_default_data(stored, parsed, raw):
    """Return the checked decoder result for a secured frame, with its provenance."""
    if not isinstance(stored, dict):
        return None
    decoded = stored.get("decoded")
    data = {**stored, **decoded} if isinstance(decoded, dict) else stored.copy()
    if not _default_key(data) or data.get("security_mode") != parsed.get("security_mode"):
        return None
    frame = data.get("frame_hex")
    if frame is not None and (not isinstance(frame, str) or frame.lower() != raw.hex()):
        return None
    return data


def _facts(protocol, raw, stored=None):
    if protocol == "ramses2":
        data = listen_home.parse_frame(raw)
        if not data or data["type"] == "request":
            return None
        selected = {"telemetry": data["telemetry"]} if "telemetry" in data else {}
    else:
        parsed = (
            listen_meters.parse_wize_frame(raw)
            if protocol == "wize-ld1200"
            else listen_meters.parse_frame(raw, mode=protocol)
        )
        if not parsed:
            return None
        from_stored = False
        if (
            parsed.get("protected")
            or parsed.get("encrypted")
            or (parsed.get("security_mode") and not _default_key(parsed))
        ):
            # Older readers retain only the checked secured envelope. Use the
            # verified stored decoder output, never an unknown-key guess.
            stored_data = _stored_default_data(stored, parsed, raw)
            if stored_data is None:
                if not _weak(parsed):
                    return None
                data = parsed
            else:
                data = {**parsed, **stored_data}
                from_stored = True
        else:
            data = parsed
        if "frame_hex" not in data and not from_stored:
            return None
        if (
            protocol != "wize-ld1200"
            and not from_stored
            and (
                (data.get("security_mode") and not _weak(data))
                or (
                    data.get("ci") not in (0x72, 0x73, 0x78, 0x79, 0x7A, 0x7B)
                    and not data.get("obfuscation")
                )
            )
        ):
            return None
        selected = {key: data[key] for key in _METER_FIELDS if key in data}
        records = {}
        for i, record in enumerate(data.get("records", []), 1):
            if metadata := {key: record[key] for key in _RECORD_FIELDS if key in record}:
                records[str(i)] = metadata
        if records:
            selected["record_metadata"] = records
        if data.get("security_mode"):
            # Keep the key provenance beside replayed default-key readings.
            selected["security_mode"] = data["security_mode"]
            for key in ("key_source", "default_key", "protection", "access_restricted"):
                if key in data:
                    selected[key] = data[key]
    readings = data.get("measurements", [])
    if readings:
        # No raw frame, link identity, existing decoded fields or free-form
        # record contents are written by replay.
        selected["measurements"] = readings
    return selected or None


class ReplayRefused(ValueError):
    """The explicit replay scope was invalid or larger than its limit."""


def _frame_table(pg):
    # radio.event is a union view on monthly replicas; replay must lock and
    # update the physical frame row, never the view or an archived fact.
    layout = dict(
        pg.execute("""SELECT relname,relkind FROM pg_catalog.pg_class
        WHERE oid IN (pg_catalog.to_regclass('radio.event'),pg_catalog.to_regclass('radio.frame'))
        """).fetchall()
    )
    if layout == {"event": "v", "frame": "p"}:
        return sql.Identifier("radio", "frame")
    if layout == {"event": "r"}:
        return sql.Identifier("radio", "event")
    raise ReplayRefused("unsupported search-copy layout")


def _check_scope(protocol, recording_id, start, stop, limit):
    if (
        protocol not in _PROTOCOLS
        or not 0 < recording_id < 2**31
        or start.utcoffset() is None
        or stop.utcoffset() is None
        or not timedelta(0) < stop - start <= timedelta(days=31)
        or not 1 <= limit <= _MAX_FRAMES
    ):
        raise ReplayRefused(
            "choose one supported protocol, recording, window of at most 31 days and limit from 1 to 1000"
        )


def replay(pg, *, protocol, recording_id, start, stop, limit, apply=False):
    """Preview or add facts to one recording and UTC window in one transaction."""
    _check_scope(protocol, recording_id, start, stop, limit)
    with pg.transaction():
        if apply:
            # Take the writer lock before observing the selection, and lock
            # the chosen rows against direct changes until commit.
            pg.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
            (locked,) = pg.execute(
                "SELECT pg_try_advisory_xact_lock(%s)", (_LOADER_LOCK,)
            ).fetchone()
            if not locked:
                raise ReplayRefused(
                    "search copy writer is busy; stop the importer and preview again"
                )
        else:
            pg.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        pg.execute("SET LOCAL statement_timeout = '5s'")
        pg.execute("SET LOCAL lock_timeout = '1s'")
        table = _frame_table(pg)
        query = sql.SQL(_SELECT).format(table=table)
        if apply:
            query += sql.SQL(" FOR NO KEY UPDATE OF f")
        rows = pg.execute(query, (_KEY, protocol, recording_id, start, stop, limit + 1)).fetchall()
        if len(rows) > limit:
            raise ReplayRefused("frame limit exceeded; narrow the window")
        changes = []
        for event_id, timestamp, raw, prior, stored, names, unowned, owner in rows:
            if (facts := _facts(protocol, raw, stored)) is None:
                continue
            readings = [
                m
                for m in facts.get("measurements", [])
                if m["name"] not in names or (m["name"] in unowned and owner is not None)
            ]
            if prior != facts or readings:
                changes.append(
                    {
                        "id": event_id,
                        "t": timestamp.isoformat(),
                        "facts": facts,
                        "readings": readings,
                        "owner": owner,
                    }
                )
        count = sum(len(change["readings"]) for change in changes)
        if apply and changes:
            patch = Jsonb(changes)
            updated = pg.execute(sql.SQL(_UPDATE).format(table=table), (_KEY, patch, _KEY)).rowcount
            count = pg.execute(_INSERT, (patch,)).rowcount
            if updated or count:
                pg.execute(_DIRTY, (recording_id,))
                pg.execute("SELECT pg_notify('viewer_load','')")
    return {"selected_frames": len(rows), "changed_frames": len(changes), "new_measurements": count}


def _instant(value):
    try:
        instant = datetime.fromisoformat(value)
        if instant.utcoffset() is not None:
            return instant.astimezone(UTC)
    except ValueError, OverflowError:
        pass
    raise argparse.ArgumentTypeError("use an ISO 8601 timestamp with an offset")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--dsn-file",
        type=Path,
        required=True,
        help="private connection settings for a disposable offline PostgreSQL search copy",
    )
    parser.add_argument("--protocol", choices=_PROTOCOLS, required=True)
    parser.add_argument("--recording-id", type=int, required=True, help="numeric ID in that copy")
    parser.add_argument(
        "--start", type=_instant, required=True, help="inclusive time with an offset"
    )
    parser.add_argument(
        "--stop",
        type=_instant,
        required=True,
        help="exclusive time with an offset; at most 31 days from start",
    )
    parser.add_argument(
        "--limit",
        type=int,
        required=True,
        help=f"stop without writing if more than this many frames match (1 to {_MAX_FRAMES})",
    )
    action = parser.add_mutually_exclusive_group()
    action.add_argument(
        "--dry-run", action="store_true", help="preview counts without writing (default)"
    )
    action.add_argument(
        "--apply",
        action="store_true",
        help="add facts and missing measurements; an import can replace them",
    )
    args = parser.parse_args(argv)
    try:
        _check_scope(args.protocol, args.recording_id, args.start, args.stop, args.limit)
        dsn = listen_search.private(args.dsn_file)
        if not dsn:
            raise ReplayRefused("connection settings required")
        with psycopg.connect(dsn, connect_timeout=5) as pg:
            report = replay(
                pg,
                protocol=args.protocol,
                recording_id=args.recording_id,
                start=args.start,
                stop=args.stop,
                limit=args.limit,
                apply=args.apply,
            )
    except ReplayRefused as exc:
        print(f"telemetry replay refused: {exc}", file=sys.stderr)
        return 1
    except (OSError, ValueError, psycopg.Error) as exc:
        # libpq can echo connection settings in its error text.
        print(f"telemetry replay failed ({type(exc).__name__})", file=sys.stderr)
        return 1
    print(json.dumps({"dry_run": not args.apply, **report}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
