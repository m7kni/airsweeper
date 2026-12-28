"""Export selected acceptances from an offline copy of the old queue, without starting it."""

import argparse
import hashlib
import json
import os
import re
import stat
import sys
from datetime import UTC, datetime
from pathlib import Path
from tempfile import NamedTemporaryFile


class Refusal(ValueError):
    """Only fixed, non-private diagnostics may be shown to the operator."""


class Parser(argparse.ArgumentParser):
    def error(self, message):
        self.exit(2, "Invalid arguments. See --help.\n")


def _node(name):
    return isinstance(name, str) and re.fullmatch("[a-z][a-z0-9_-]{0,23}", name)


def select(raw: bytes, stems: list[str], expected: int) -> dict[int, str]:
    """Match exact absolute stems or unique basenames to one-based plan ordinals."""
    if (
        not isinstance(stems, list)
        or expected < 1
        or len(stems) != expected
        or not all(isinstance(s, str) and s for s in stems)
        or len(set(stems)) != expected
    ):
        raise Refusal("Invalid selection or count.")
    wanted = set(stems)
    found = set()
    selected = {}
    seen = set()
    for ordinal, line in enumerate(raw.splitlines(), 1):
        entry = json.loads(line)
        metadata = entry["metadata"]
        path = Path(metadata)
        if (
            not path.is_absolute()
            or path in seen
            or not metadata.endswith(".sigmf-meta")
            or not entry["channels"]
            or type(entry["memory_mib"]) is not int
            or entry["memory_mib"] < 1
            or not 1 <= entry.get("sensor_workers", 1) <= 8
            or (entry.get("only_node") is not None and not _node(entry["only_node"]))
        ):
            raise Refusal("Invalid plan.")
        seen.add(path)
        matches = wanted.intersection((metadata.removesuffix(".sigmf-meta"), path.stem))
        if len(matches) > 1 or found.intersection(matches):
            raise Refusal("Ambiguous selection.")
        if matches:
            found.update(matches)
            selected[ordinal] = metadata
    if found != wanted:
        raise Refusal("Selection not in plan.")
    return selected


def _private(path):
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)) as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise Refusal("Private settings required.")
        dsn = stream.read().strip()
        if not dsn:
            raise Refusal("Missing settings.")
        return dsn


def _controls(pg, plan):
    controls = pg.execute(
        "SELECT node, mode, hold_load FROM radio.harvest_control WHERE plan=%s ORDER BY node",
        (plan,),
    ).fetchall()
    nodes = set()
    for control in controls:
        node = control["node"]
        if (
            node in nodes
            or (node != "" and not _node(node))
            or control["mode"] not in ("pause", "drain", "resume", "stop")
            or control["hold_load"] is not False
        ):
            raise Refusal("Invalid control or load held.")
        nodes.add(node)
    if "" not in nodes:
        raise Refusal("Missing plan control.")
    return controls


def _rows(pg, plan, selected):
    rows = pg.execute(
        """SELECT ordinal, state, node, attempt, artifact, digest, accepted, legacy_id,
                          load_error, error FROM radio.harvest_job
                          WHERE plan=%s AND ordinal=ANY(%s::int[]) ORDER BY ordinal""",
        (plan, list(selected)),
    ).fetchall()
    if [row["ordinal"] for row in rows] != sorted(selected):
        raise Refusal("Missing or repeated ordinal.")
    legacy = set()
    snapshots = set()
    for row in rows:
        if (
            row["state"] != "done"
            or row["error"] is not None
            or row["load_error"] is not None
            or not re.fullmatch("[0-9a-f]{64}", row["digest"] or "")
        ):
            raise Refusal("Invalid acceptance or load error.")
        rid = row["legacy_id"]
        if rid is None:
            if (
                not _node(row["node"])
                or row["attempt"] < 1
                or row["artifact"] != row["attempt"]
                or not isinstance(row["accepted"], datetime)
                or row["accepted"].tzinfo is None
            ):
                raise Refusal("Invalid artifact acceptance.")
            row["accepted"] = row["accepted"].astimezone(UTC).isoformat()
        else:
            snapshots.add(row["digest"])
            if (
                rid < 1
                or rid in legacy
                or len(snapshots) != 1
                or row["attempt"] != 0
                or any(row[k] is not None for k in ("node", "artifact", "accepted"))
            ):
                raise Refusal("Invalid closed store acceptance.")
            legacy.add(rid)
        row.update(metadata=selected[row["ordinal"]], loaded=None)
    return rows, len(legacy)


def _write(output, header, rows):
    # Link only a finished private file. Unlike replace(), link fails on any existing name.
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=output.parent) as stream:
        for record in (header, *rows):
            print(json.dumps(record, allow_nan=False), file=stream)
        stream.flush()
        os.fsync(stream.fileno())
        os.link(stream.name, output)


def main():
    """Read one consistent snapshot and create a private, selected-only JSONL file."""
    parser = Parser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--plan", type=Path, required=True)
    parser.add_argument("--release", required=True)
    parser.add_argument("--stems", type=Path, required=True)
    parser.add_argument("--expected", type=int, required=True)
    parser.add_argument("--dsn-file", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    try:
        import psycopg
        from psycopg.rows import dict_row
    except ImportError:
        sys.exit("Install the search extra.")
    try:
        if not args.release:
            raise Refusal("Missing release.")
        raw = args.plan.read_bytes()
        # Match leases.read_plan without importing the harvest or its database setup.
        plan = hashlib.sha256(args.release.encode() + b"\0" + raw).hexdigest()
        selected = select(raw, json.loads(args.stems.read_bytes()), args.expected)
        with psycopg.connect(_private(args.dsn_file), connect_timeout=10) as pg:
            pg.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            with pg.cursor(row_factory=dict_row) as cursor:
                controls = _controls(cursor, plan)
                rows, legacy = _rows(cursor, plan, selected)
        header = {
            "version": 1,
            "plan": plan,
            "release": args.release,
            "plan_sha256": hashlib.sha256(raw).hexdigest(),
            "expected": args.expected,
            "artifacts": len(rows) - legacy,
            "legacy": legacy,
            "exported_at": datetime.now(UTC).isoformat(),
            "controls": controls,
        }
        _write(args.output, header, rows)
    except Refusal as exc:
        sys.exit(str(exc))
    except FileExistsError:
        sys.exit("Destination already exists.")
    except OSError, ValueError, TypeError, KeyError, OverflowError, RecursionError, psycopg.Error:
        sys.exit("Export failed. Check private inputs, database and destination.")
    print(f"Exported {len(rows)} rows: {len(rows) - legacy} artifacts, {legacy} legacy.")


if __name__ == "__main__":
    main()
