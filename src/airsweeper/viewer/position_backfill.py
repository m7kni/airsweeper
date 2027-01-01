"""Repair existing DMR position and measurement links in an event ID range."""

import argparse
import sys
from pathlib import Path

import psycopg

from airsweeper.listen_search import private
from airsweeper.viewer.content import ENCRYPTED

_MAX_RANGE = 10_000
# Materialise the small typed-row range before reaching the event view. The loader
# copies the event time into each row, so the lookup also prunes frame months.
_CANDIDATES = f"""WITH eligible AS MATERIALIZED (
    SELECT event_id,t,true AS position_row FROM radio.position
    WHERE event_id>=%(first)s AND event_id<%(stop)s AND party_id IS NULL
      AND format IN ('dmr-lrrp','dmr-hytera','dmr-locn','dmr-lip','dmr-gps','dmr-udt')
    UNION ALL
    SELECT event_id,t,false FROM radio.measurement
    WHERE event_id>=%(first)s AND event_id<%(stop)s AND party_id IS NULL
), clear AS MATERIALIZED (
    SELECT DISTINCT o.event_id FROM eligible o CROSS JOIN LATERAL (
        SELECT e.id FROM radio.event e JOIN radio.protocol proto ON proto.id=e.protocol_id
        LEFT JOIN radio.call c ON c.event_id=e.id
        WHERE e.id=o.event_id AND e.t=o.t AND e.checked='passed' AND NOT {ENCRYPTED}
          AND (o.position_row OR proto.name LIKE 'dmr%%')
        OFFSET 0
    ) e
), choices AS (
    SELECT o.event_id,p.scheme,min(p.id) party_id,count(DISTINCT p.id) scheme_parties,
      CASE p.scheme
        WHEN 'icao24' THEN 1 WHEN 'dmr-radio' THEN 2 WHEN 'tetra-ssi' THEN 3
        WHEN 'p25-radio' THEN 4 WHEN 'nxdn-radio' THEN 5 WHEN 'dpmr-radio' THEN 6
        WHEN 'callsign' THEN 7 WHEN 'registration' THEN 8 WHEN 'ysf-radio' THEN 9
        WHEN 'mmsi' THEN 10 WHEN 'sonde' THEN 11 WHEN 'meshtastic' THEN 12
        WHEN 'meshcore' THEN 13 WHEN 'beacon-406' THEN 14 WHEN 'inmarsat-mes' THEN 15
        ELSE 100
      END priority
    FROM clear o JOIN radio.event_party ep ON ep.event_id=o.event_id
    JOIN radio.party p ON p.id=ep.party_id
    WHERE ep.role IN ('sender','source','device')
    GROUP BY o.event_id,p.scheme
), ranked AS (
    SELECT choices.*,row_number() OVER (
      PARTITION BY event_id ORDER BY CASE WHEN scheme='ip' THEN 1 ELSE 0 END,priority,scheme
    ) choice FROM choices
), candidates AS (
    SELECT event_id,party_id FROM ranked WHERE choice=1 AND scheme_parties=1
)"""


def repair(pg: psycopg.Connection, first: int, stop: int, *, apply: bool = False) -> int:
    """Count or repair unowned, checked DMR rows in [first, stop) on an idle connection."""
    if not 1 <= first < stop < 2**63 or stop - first > _MAX_RANGE:
        raise ValueError(f"choose a positive event ID range of at most {_MAX_RANGE} IDs")
    bounds = {"first": first, "stop": stop}
    with pg.transaction():
        if not apply:
            pg.execute("SET TRANSACTION READ ONLY")
        pg.execute("SET LOCAL lock_timeout='2s'; SET LOCAL statement_timeout='15s'")
        if apply:
            # The search loader replaces event IDs under this same transaction lock.
            pg.execute("SELECT pg_advisory_xact_lock(119323301)")
            row = pg.execute(
                _CANDIDATES
                + """, repaired_positions AS (
                    UPDATE radio.position o SET party_id=c.party_id
                    FROM candidates c JOIN eligible x ON x.event_id=c.event_id AND x.position_row
                    WHERE o.event_id=c.event_id AND o.party_id IS NULL RETURNING o.event_id
                ), repaired_measurements AS (
                    UPDATE radio.measurement m SET party_id=c.party_id
                    FROM candidates c JOIN eligible x ON x.event_id=c.event_id AND NOT x.position_row
                    WHERE m.event_id=c.event_id AND m.party_id IS NULL RETURNING m.event_id
                )
                SELECT (SELECT count(*) FROM repaired_positions)
                  + (SELECT count(*) FROM repaired_measurements)""",
                bounds,
            ).fetchone()
        else:
            row = pg.execute(
                _CANDIDATES
                + " SELECT count(*) FROM eligible o JOIN candidates c ON c.event_id=o.event_id",
                bounds,
            ).fetchone()
        assert row is not None
        return row[0]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dsn-file", required=True, type=Path, help="private search copy DSN file")
    parser.add_argument("--first-event", type=int, required=True, help="inclusive event ID bound")
    parser.add_argument("--stop-event", type=int, required=True, help="exclusive event ID bound")
    parser.add_argument("--apply", action="store_true", help="write changes; by default only count")
    args = parser.parse_args(argv)
    try:
        with psycopg.connect(private(args.dsn_file), autocommit=True, connect_timeout=5) as pg:
            count = repair(pg, args.first_event, args.stop_event, apply=args.apply)
    except OSError, ValueError, psycopg.Error:
        print(
            "DMR backfill failed; check the private DSN file, event ID range and copy access.",
            file=sys.stderr,
        )
        return 1
    print(f"{'Updated' if args.apply else 'Would update'} {count} DMR position/measurement rows.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
