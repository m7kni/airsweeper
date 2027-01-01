"""Repair existing LRRP station links in one operator-selected event ID range."""

import argparse
import sys
from pathlib import Path

import psycopg

from airsweeper.listen_search import private
from airsweeper.viewer.content import ENCRYPTED

_MAX_RANGE = 10_000
_CANDIDATES = f"""WITH candidates AS (
    SELECT o.event_id,min(p.id) FILTER (WHERE p.scheme='dmr-radio') AS party_id
    FROM radio.position o JOIN radio.event e ON e.id=o.event_id
    LEFT JOIN radio.call c ON c.event_id=e.id
    JOIN radio.event_party ep ON ep.event_id=e.id JOIN radio.party p ON p.id=ep.party_id
    WHERE o.event_id>=%s AND o.event_id<%s AND o.party_id IS NULL AND o.format='dmr-lrrp'
      AND e.checked='passed' AND NOT {ENCRYPTED} AND ep.role IN ('sender','source','device')
    GROUP BY o.event_id
    HAVING count(DISTINCT p.id) FILTER (WHERE p.scheme<>'ip')=1
      AND bool_or(p.scheme='dmr-radio') AND bool_or(p.scheme='ip')
)"""


def repair(pg: psycopg.Connection, first: int, stop: int, *, apply: bool = False) -> int:
    """Count or repair unowned, checked LRRP fixes in [first, stop) on an idle connection."""
    if not 1 <= first < stop < 2**63 or stop - first > _MAX_RANGE:
        raise ValueError(f"choose a positive event ID range of at most {_MAX_RANGE} IDs")
    with pg.transaction():
        if not apply:
            pg.execute("SET TRANSACTION READ ONLY")
        pg.execute("SET LOCAL lock_timeout='2s'; SET LOCAL statement_timeout='15s'")
        if apply:
            # The search loader replaces event IDs under this same transaction lock.
            pg.execute("SELECT pg_advisory_xact_lock(119323301)")
            return pg.execute(
                _CANDIDATES
                + """ UPDATE radio.position o SET party_id=candidates.party_id
                FROM candidates WHERE o.event_id=candidates.event_id AND o.party_id IS NULL""",
                (first, stop),
            ).rowcount
        row = pg.execute(_CANDIDATES + " SELECT count(*) FROM candidates", (first, stop)).fetchone()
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
            "LRRP backfill failed; check the private DSN file, event ID range and copy access.",
            file=sys.stderr,
        )
        return 1
    print(f"{'Updated' if args.apply else 'Would update'} {count} LRRP positions.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
