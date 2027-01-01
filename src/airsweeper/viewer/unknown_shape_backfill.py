"""Fill missing measurements on one batch of existing Unknown rows."""

import argparse
import json
import os
from pathlib import Path
from stat import S_ISDIR
from uuid import UUID

import psycopg

from airsweeper import config
from airsweeper.harvest import progress
from airsweeper.listen_search import private
from airsweeper.viewer.settings import resolve

_MAX_BATCH = 1000

# Take a page of projected rows before filtering or touching the source. In
# particular, an empty join result does not end the pass or stretch the scan.
# The event UID is the first half of a loader key; still match the full key and
# recording. The LATERAL lookups use the recording, event and shape indexes even
# when one recording has many events. Group labels do not affect measurements.
_READ = """WITH batch AS MATERIALIZED (
    SELECT recording,key,occupied_hz,line_hz FROM viewer_derived.unknown_signal
    {continuation} ORDER BY recording,key LIMIT %(size)s
)
SELECT b.recording,b.key,
    CASE WHEN b.occupied_hz IS NULL AND s.occupied_hz>0 AND s.occupied_hz<'Infinity'
        THEN s.occupied_hz END,
    CASE WHEN b.line_hz IS NULL AND s.line_hz>0 AND s.line_hz<'Infinity' THEN s.line_hz END
FROM batch b LEFT JOIN LATERAL (
    SELECT e.id FROM radio.recording r CROSS JOIN LATERAL (
        SELECT e.id FROM radio.event e JOIN radio.protocol p ON p.id=e.protocol_id
        WHERE e.recording_id=r.id AND e.event_key=b.key
            AND e.uid=CASE WHEN b.key ~ '^[0-9a-f]{64}$' THEN left(b.key,32)::uuid END
            AND e.kind='signal' AND p.name='unknown' OFFSET 0
    ) e WHERE r.uid=b.recording AND (b.occupied_hz IS NULL OR b.line_hz IS NULL)
    OFFSET 0
) e ON true LEFT JOIN LATERAL (
    SELECT occupied_hz,line_hz FROM radio.signal_shape
    WHERE event_id=e.id AND evidence IN ('structured','strong') OFFSET 0
) s ON true ORDER BY b.recording,b.key"""
_NEXT = "WHERE (recording,key)>(%(recording)s,%(key)s)"
_WRITE = """UPDATE viewer_derived.unknown_signal
SET occupied_hz=coalesce(occupied_hz,%s),line_hz=coalesce(line_hz,%s)
WHERE recording=%s AND key=%s"""


def _checkpoint(path: Path) -> tuple[UUID, str] | None:
    folder = path.parent.stat()
    if not S_ISDIR(folder.st_mode) or folder.st_uid != os.getuid() or folder.st_mode & 0o077:
        raise ValueError("use a private checkpoint directory")
    try:
        state = json.loads(private(path))
    except FileNotFoundError:
        return None
    if (
        not isinstance(state, dict)
        or set(state) != {"recording", "key"}
        or not all(isinstance(value, str) for value in state.values())
    ):
        raise ValueError("invalid checkpoint")
    return UUID(state["recording"]), state["key"]


def _batch(dsn: str, path: Path, size: int) -> dict[str, int | bool]:
    after = _checkpoint(path)
    args: dict[str, int | str | UUID] = {"size": size}
    if after is not None:
        args.update(recording=after[0], key=after[1])
    with psycopg.connect(dsn, autocommit=True, connect_timeout=5) as pg, pg.transaction():
        # A concurrent row replacement cannot mix the read and write snapshots.
        pg.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        pg.execute("""SET LOCAL search_path=pg_catalog; SET LOCAL lock_timeout='2s';
            SET LOCAL statement_timeout='15s'; SET LOCAL transaction_timeout='30s';
            SET LOCAL enable_seqscan=off; SET LOCAL constraint_exclusion=on; SET LOCAL jit=off""")
        if pg.execute("SELECT rolsuper FROM pg_roles WHERE rolname=current_user").fetchone() != (
            False,
        ):
            raise ValueError("use a non-superuser viewer edit role")
        rows = pg.execute(_READ.format(continuation=_NEXT if after else ""), args).fetchall()
        updates = [(o, l, r, k) for r, k, o, l in rows if o is not None or l is not None]
        updated = 0
        if updates:
            # One indexed primary-key update per match, pipelined in the same transaction.
            with pg.cursor() as cur:
                cur.executemany(_WRITE, updates)
                updated = cur.rowcount
    # If commit succeeds but saving the cursor fails, the same page can be replayed.
    if rows:
        recording, key, _, _ = rows[-1]
        progress.write(path, {"recording": str(recording), "key": key})
    return {"scanned": len(rows), "updated": updated, "done": len(rows) < size}


def main(argv: list[str] | None = None) -> int:
    """Run one explicit batch with the configured edit role. Report only counts and completion."""
    parser = argparse.ArgumentParser(
        prog="airsweeper viewer backfill-unknown-shapes", description=__doc__
    )
    parser.add_argument("--config", required=True, type=Path, help="viewer configuration")
    parser.add_argument("--checkpoint", required=True, type=Path, help="private continuation file")
    parser.add_argument(
        "--batch-size", type=int, default=250, help="maximum rows to scan (1 to 1000)"
    )
    parser.add_argument(
        "--apply", required=True, action="store_true", help="write the missing measurements"
    )
    args = parser.parse_args(argv)
    if not 1 <= args.batch_size <= _MAX_BATCH:
        parser.error("batch size must be from 1 to 1000")
    try:
        settings = resolve(config.load(args.config).viewer, args.config.parent, auth_supported=True)
        if not settings.edit_dsn:
            raise ValueError("the viewer needs edit_dsn_file")
        result = _batch(settings.edit_dsn, args.checkpoint, args.batch_size)
    except OSError, ValueError, psycopg.Error:
        parser.exit(
            1,
            "Could not backfill unknown shapes. Check the edit role, schema and private checkpoint, then retry.\n",
        )
    except KeyboardInterrupt:
        parser.exit(130, "Unknown shape backfill interrupted. Retry with the same checkpoint.\n")
    print(json.dumps(result))
    return 0
