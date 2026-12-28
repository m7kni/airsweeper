"""Operator-only export of complete UTC months from a dedicated replica."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import stat
import sys
import tempfile
from collections.abc import Sequence
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from airsweeper import listen_search, sigmf

_BATCH = 4096
_NAME = re.compile(r"(burst|frame)_([0-9]{6})")


def _sha(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _months(pg: Any, before: date) -> dict[date, list[str]]:
    """Trust the attached bounds, not a date guessed from a table name."""
    closed: dict[date, list[str]] = {}
    for parent, name, bounds in pg.execute("""SELECT p.relname,c.relname,
            pg_get_expr(c.relpartbound,c.oid) FROM pg_inherits i
            JOIN pg_class p ON p.oid=i.inhparent JOIN pg_class c ON c.oid=i.inhrelid
            WHERE p.oid IN ('radio.frame'::regclass,'radio.burst'::regclass)
            AND c.relnamespace='radio'::regnamespace AND c.relkind='r' ORDER BY c.relname"""):
        match = _NAME.fullmatch(name)
        if not match or match[1] != parent:
            raise ValueError("unexpected telemetry partition")
        start = date(int(match[2][:4]), int(match[2][4:]), 1)
        end = date(start.year + start.month // 12, start.month % 12 + 1, 1)
        if bounds != f"FOR VALUES FROM ('{start} 00:00:00+00') TO ('{end} 00:00:00+00')":
            raise ValueError("unexpected telemetry bounds")
        if end <= before:
            closed.setdefault(start, []).append(name)
    if any(len(names) != 2 for names in closed.values()):
        raise ValueError("missing paired partition")
    return closed


def _checksum(digest: Any, row: Sequence[Any]) -> None:
    # Include typed projections as well as the complete PostgreSQL row. Never
    # parse arbitrary JSON numbers through Python floats when storing evidence.
    t, recording, decoder, hz, data = row
    digest.update(f"{t.isoformat()} {recording} {decoder} {hz} ".encode())
    digest.update(data.encode())
    digest.update(b"\n")


def _export(pg: Any, folder: Path, name: str) -> dict[str, Any]:
    import pyarrow as pa
    import pyarrow.parquet as pq
    from psycopg import sql

    table = sql.Identifier("radio", name)
    count, lo, hi, total = pg.execute(
        sql.SQL("SELECT count(*),min(t),max(t),coalesce(sum(freq_hz),0) FROM {}").format(table)
    ).fetchone()
    path = folder / (name + ".parquet")
    schema = pa.schema(
        [
            ("t", pa.timestamp("us", tz="UTC")),
            ("recording_id", pa.int32()),
            ("decoder_id", pa.int16()),
            ("freq_hz", pa.int64()),
            ("data", pa.string()),
        ]
    )
    digest = hashlib.sha256()
    with pg.cursor(name="export_month") as cursor, path.open("xb") as stream:
        cursor.execute(
            sql.SQL(
                "SELECT t,recording_id,decoder_id,freq_hz,row_to_json(x)::text FROM {} x"
            ).format(table)
        )
        with pq.ParquetWriter(stream, schema, compression="zstd") as writer:
            while rows := cursor.fetchmany(_BATCH):
                for row in rows:
                    _checksum(digest, row)
                writer.write_table(
                    pa.Table.from_arrays(list(zip(*rows, strict=True)), schema=schema)
                )
        stream.flush()
        os.fsync(stream.fileno())
    return {
        "file": path.name,
        "sha256": _sha(path),
        "rows_sha256": digest.hexdigest(),
        "count": count,
        "first": lo.isoformat() if lo else None,
        "last": hi.isoformat() if hi else None,
        "hz_sum": int(total),
    }


def _verify(folder: Path, expected: bytes) -> None:
    import pyarrow.parquet as pq

    path = folder / "manifest.json"
    if path.read_bytes() != expected or (folder / "manifest.sha256").read_text() != _sha(path):
        raise ValueError("archive manifest mismatch")
    for entry in json.loads(expected)["partitions"]:
        source = folder / entry["file"]
        if _sha(source) != entry["sha256"]:
            raise ValueError("archive file mismatch")
        count = total = 0
        lo = hi = None
        digest = hashlib.sha256()
        with pq.ParquetFile(source) as data:
            for i in range(data.num_row_groups):
                group = data.metadata.row_group(i)
                if any(group.column(j).compression != "ZSTD" for j in range(group.num_columns)):
                    raise ValueError("archive is not Zstd compressed")
            for batch in data.iter_batches(batch_size=_BATCH):
                for row in zip(*(column.to_pylist() for column in batch.columns), strict=True):
                    _checksum(digest, row)
                    stamp = row[0].isoformat()
                    lo = min(lo or stamp, stamp)
                    hi = max(hi or stamp, stamp)
                    count += 1
                    total += row[3]
        if (count, lo, hi, total, digest.hexdigest()) != (
            entry["count"],
            entry["first"],
            entry["last"],
            entry["hz_sum"],
            entry["rows_sha256"],
        ):
            raise ValueError("archive records differ from the database")


def _detach(pg: Any, months: dict[date, list[str]], digest: bytes) -> None:
    from psycopg import sql

    for start, names in months.items():
        pg.execute(
            "INSERT INTO radio.archived_month(first_day,manifest_sha256) VALUES(%s,%s)",
            (start, digest),
        )
        for name in names:
            table = sql.Identifier("radio", name)
            parent = name.split("_")[0]
            if parent == "frame":
                # Retain the hot parent for facts that remain searchable after
                # detachment, without retaining bulk control payloads or GIN keys.
                pg.execute(
                    sql.SQL("""INSERT INTO radio.archived_fact(id,t,sample_start,freq_hz,uid,
                        recording_id,seconds,bandwidth_hz,snr_db,level_db,protocol_id,decoder_id,
                        kind,checked,encrypted,frame_type,event_key_bytes)
                    SELECT id,t,sample_start,freq_hz,uid,recording_id,seconds,bandwidth_hz,snr_db,
                        level_db,protocol_id,decoder_id,kind,checked,encrypted,frame_type,event_key_bytes
                    FROM {} f WHERE EXISTS(SELECT FROM radio.position WHERE event_id=f.id)
                    OR EXISTS(SELECT FROM radio.measurement WHERE event_id=f.id)
                    OR EXISTS(SELECT FROM radio.document WHERE event_id=f.id)""").format(table)
                )
            pg.execute(
                sql.SQL("ALTER TABLE {} DETACH PARTITION {}").format(
                    sql.Identifier("radio", parent), table
                )
            )
            pg.execute(sql.SQL("DROP TABLE {}").format(table))


def archive(pg: Any, root: Path, before: date, *, detach: bool = False) -> Path | None:
    """Export and verify the entire selection before any transactional detach."""
    from airsweeper.viewer import migrate

    info = root.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError("choose a private archive directory")
    if before > datetime.now(UTC).date():
        raise ValueError("choose a cutoff no later than today")
    with pg.transaction():
        pg.execute(
            "SET LOCAL lock_timeout='10s'; SET LOCAL timezone='UTC'; SET LOCAL datestyle='ISO, YMD'"
        )
        pg.execute("SELECT pg_advisory_xact_lock(119323301)")
        expected = migrate._installed_checksums(["radio"])["radio"]
        if migrate._checked_history(pg, "radio", expected) != expected:
            raise ValueError("incomplete radio migration history")
        # SHARE also locks the leaves against direct writers and concurrent DDL.
        pg.execute("LOCK TABLE radio.frame,radio.burst IN SHARE MODE")
        months = _months(pg, before)
        if not months:
            return None
        folder = Path(tempfile.mkdtemp(prefix="telemetry-", dir=root))
        entries = [_export(pg, folder, name) for pair in months.values() for name in pair]
        manifest = json.dumps({"version": 1, "partitions": entries}, sort_keys=True).encode()
        digest = hashlib.sha256(manifest)
        for name, content in (
            ("manifest.json", manifest),
            ("manifest.sha256", digest.hexdigest().encode()),
        ):
            with (folder / name).open("xb") as stream:
                stream.write(content)
                stream.flush()
                os.fsync(stream.fileno())
        sigmf.sync_folder(folder)
        sigmf.sync_folder(root)
        _verify(folder, manifest)
        if detach:
            _detach(pg, months, digest.digest())
        return folder


def historical_counts(pg: Any, folder: Path) -> dict[str, list[tuple[int, int, int]]]:
    """Read one server-local export through a separately provisioned pg_duckdb."""
    from psycopg import sql

    # The operator specifies a mounted directory, not a URI or a glob.
    if (
        not folder.is_absolute()
        or len(folder.parts) < 2
        or any(
            part == ".." or not re.fullmatch(r"[A-Za-z0-9_.-]+", part) for part in folder.parts[1:]
        )
    ):
        raise ValueError("use an absolute local directory on the analytics server")
    result = {}
    with pg.transaction():
        pg.execute("SET TRANSACTION READ ONLY")
        for parent in ("burst", "frame"):
            source = sql.Literal(str(folder / (parent + "_??????.parquet")))
            result[parent] = pg.execute(
                sql.SQL("""SELECT r['recording_id']::integer,
                r['decoder_id']::integer,count(*)::bigint FROM read_parquet({}) r
                GROUP BY 1,2 ORDER BY 1,2""").format(source)
            ).fetchall()
    return result


def command(argv: Sequence[str]) -> int:
    """No retention timer: an operator must explicitly authorise each detach."""
    parser = argparse.ArgumentParser(prog="airsweeper archive", allow_abbrev=False)
    actions = parser.add_subparsers(dest="action", required=True)
    export = actions.add_parser(
        "detach-partitions", help="export complete UTC months", allow_abbrev=False
    )
    counts = actions.add_parser(
        "counts", help="read a mounted export on a pg_duckdb server", allow_abbrev=False
    )
    for action in (export, counts):
        action.add_argument("--dsn-file", type=Path, required=True)
        action.add_argument("--directory", type=Path, required=True)
    export.add_argument(
        "--before", type=date.fromisoformat, required=True, help="UTC cutoff, complete months only"
    )
    export.add_argument(
        "--detach", action="store_true", help="drop the selected partitions after verified export"
    )
    args = parser.parse_args(argv)
    try:
        import psycopg

        if args.action == "detach-partitions":
            import pyarrow.parquet  # noqa: F401 - check the optional extra before taking database locks
    except ImportError:
        print("Install the archive extra first.", file=sys.stderr)
        return 2
    try:
        with psycopg.connect(listen_search.private(args.dsn_file), autocommit=True) as pg:
            if args.action == "counts":
                print(json.dumps(historical_counts(pg, args.directory)))
                return 0
            folder = archive(pg, args.directory, args.before, detach=args.detach)
    except (ValueError, OSError, psycopg.Error) as exc:
        print(
            f"Archive failed ({type(exc).__name__}). Check the files and database before retrying.",
            file=sys.stderr,
        )
        return 1
    print(folder or "No complete months selected.")
    return 0
