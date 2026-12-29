"""Restore exported winners offline. Neither the directories nor a load mark proves acceptance."""

import hashlib
import json
import re
import sqlite3
from datetime import datetime
from pathlib import Path

from . import bundles, leases, replica
from .leases import PlanError

_HEADER = {
    "version",
    "plan",
    "release",
    "plan_sha256",
    "expected",
    "artifacts",
    "legacy",
    "exported_at",
    "controls",
}
_RECEIPT = (
    "ordinal",
    "state",
    "node",
    "attempt",
    "artifact",
    "accepted",
    "digest",
    "legacy_id",
    "error",
    "load_error",
)
_ROW = {*_RECEIPT, "metadata", "loaded"}


def _unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise PlanError("duplicate acceptance field")
    return obj


def _time(value):
    try:
        stamp = datetime.fromisoformat(value)
    except (TypeError, ValueError) as exc:
        raise PlanError("invalid acceptance timestamp") from exc
    if stamp.tzinfo is None:
        raise PlanError("acceptance timestamp needs a time zone")
    return stamp


def _controls(controls):
    seen = set()
    if not isinstance(controls, list):
        raise PlanError("invalid acceptance controls")
    for control in controls:
        if (
            not isinstance(control, dict)
            or control.keys() != {"node", "mode", "hold_load"}
            or control["mode"] not in ("pause", "drain", "resume", "stop")
            or control["hold_load"] is not False
        ):
            raise PlanError("invalid acceptance control or load hold")
        node = control["node"]
        if node != "":
            leases.node_name(node)
        if node in seen:
            raise PlanError("duplicate acceptance control")
        seen.add(node)
    if "" not in seen:
        raise PlanError("missing plan control")


def _receipt(row, entries, seen):
    if not isinstance(row, dict) or row.keys() != _ROW:
        raise PlanError("invalid acceptance fields")
    i = row["ordinal"]
    if type(i) is not int or not 1 <= i <= len(entries) or i in seen:
        raise PlanError("invalid or repeated acceptance ordinal")
    if (
        row["metadata"] != entries[i - 1]["metadata"]
        or row["state"] != "done"
        or row["error"] is not None
        or row["load_error"] is not None
        or not isinstance(row["digest"], str)
        or not re.fullmatch("[0-9a-f]{64}", row["digest"])
        or type(row["attempt"]) is not int
    ):
        raise PlanError(f"invalid acceptance at ordinal {i}")
    if row["loaded"] is not None:
        _time(row["loaded"])
    rid, artifact = row["legacy_id"], row["artifact"]
    if rid is None:
        leases.node_name(row["node"])
        row["accepted"] = _time(row["accepted"])
        if type(artifact) is not int or not 0 < artifact < 2**63 or artifact != row["attempt"]:
            raise PlanError(f"invalid accepted attempt at ordinal {i}")
    elif (
        type(rid) is not int
        or not 0 < rid < 2**63
        or artifact is not None
        or row["attempt"] != 0
        or row["node"] is not None
        or row["accepted"] is not None
    ):
        raise PlanError(f"invalid closed store reference at ordinal {i}")
    return i


def _read(path, expected, plan, release, raw, entries):
    try:
        lines = path.read_bytes().splitlines()
        if len(lines) != expected + 1:
            raise PlanError("wrong acceptance count")
        header, *rows = [json.loads(line, object_pairs_hook=_unique) for line in lines]
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise PlanError("cannot read acceptance export") from exc
    if (
        not isinstance(header, dict)
        or header.keys() != _HEADER
        or any(type(header[k]) is not int for k in ("version", "expected", "legacy", "artifacts"))
        or header["version"] != 1
        or header["plan"] != plan
        or header["release"] != release
        or header["plan_sha256"] != hashlib.sha256(raw).hexdigest()
    ):
        raise PlanError("invalid acceptance header or wrong plan")
    _time(header["exported_at"])
    _controls(header["controls"])
    selected = {}
    for row in rows:
        i = _receipt(row, entries, selected)
        selected[i] = row
    legacy = sum(row["legacy_id"] is not None for row in rows)
    if (
        header["expected"] != expected
        or header["legacy"] != legacy
        or header["artifacts"] != expected - legacy
    ):
        raise PlanError("wrong acceptance totals")
    return selected


def _identity(db, row):
    # The stamp binds the exact plan metadata path to the data location, even
    # when neither original exists. Never guess a suffix or match a basename.
    source = row["metadata"]
    rid = row["legacy_id"] or 1
    if row["legacy_id"] is None and (
        db.execute("SELECT id FROM recordings").fetchall() != [(1,)]
        or db.execute("SELECT path FROM indexed_input").fetchall() != [(source,)]
        or db.execute("SELECT DISTINCT path FROM work").fetchall() != [(source,)]
    ):
        raise PlanError("unexpected worker recording")
    stamp = db.execute("SELECT stamp FROM indexed_input WHERE path=?", (source,)).fetchone()
    recording = db.execute(
        """SELECT i.uid,i.location,r.start,r.radio,r.centre_hz,r.rate
        FROM recordings r JOIN recording_identity i ON i.recording=r.id WHERE r.id=?""",
        (rid,),
    ).fetchone()
    work = db.execute("SELECT DISTINCT state FROM work WHERE path=?", (source,)).fetchall()
    if not stamp or not recording or not recording[0] or work != [("done",)]:
        raise PlanError("missing recording identity or incomplete work")
    fields, name, *_ = json.loads(stamp[0])
    if (
        not isinstance(name, str)
        or not name
        or Path(name).is_absolute()
        or str(Path(source).parent / name) != recording[1]
        or fields != list(recording[2:])
    ):
        raise PlanError("recording identity mismatch")
    # Match the UUID that listen_search.sync will use for this recording.
    uid = recording[0]
    if not re.fullmatch("[0-9a-f]{64}", uid):
        uid = hashlib.sha256(uid.encode()).hexdigest()
    return uid[:32]


def _verify(selected, root, legacy):
    snapshot = None
    historical = 0
    legacy_counts = {}
    seen = set()
    for i, row in selected.items():
        label = f"{i}/{row['artifact']}/harvest.db" if row["legacy_id"] is None else "--legacy"
        try:
            first = True
            if row["legacy_id"] is None:
                folder = root / str(i) / str(row["artifact"])
                bundles.verify(folder, row["digest"])
                path = folder / "harvest.db"
                replica._check_layout(path)
            else:
                if not legacy:
                    raise PlanError("provide the frozen store with --legacy")
                path = legacy.absolute()
                first = snapshot is None
                if first:
                    replica.check_legacy_privacy(path)
                    snapshot = bundles.sha(path)
                if row["digest"] != snapshot:
                    raise PlanError("wrong closed store digest")
                if first:
                    replica._check_layout(path)
            with bundles.immutable(path) as db:
                # A matching manifest does not prove that result minutes still
                # belong to work. Check each immutable store once, not per job.
                if first and db.execute("PRAGMA foreign_key_check").fetchone():
                    raise PlanError("inconsistent result store")
                uid = _identity(db, row)
                if row["legacy_id"] is None:
                    if replica.without_observations(db):
                        historical += db.execute("SELECT count(*) FROM calls").fetchone()[0]
                else:
                    # Scan a shared snapshot once, counting only selected recordings.
                    if first and replica.without_observations(db):
                        legacy_counts = dict(
                            db.execute("SELECT recording,count(*) FROM calls GROUP BY recording")
                        )
                    historical += legacy_counts.get(row["legacy_id"], 0)
            if uid in seen:
                raise PlanError("repeated recording identity")
            seen.add(uid)
        except PlanError as exc:
            raise PlanError(f"cannot verify {label} at ordinal {i}: {exc}") from exc
        except (OSError, sqlite3.Error, ValueError, TypeError, KeyError) as exc:
            raise PlanError(f"cannot verify {label} at ordinal {i}") from exc
    return historical


def restore(pg, cfg, plan, entries, raw, path, expected, legacy):
    """Validate all sources first. Install only the winners or confirm an exact repeat."""
    selected = _read(path, expected, plan, cfg["release"], raw, entries)
    historical = _verify(selected, Path(cfg["results"]) / plan, legacy)
    with pg.transaction():
        exists, jobs_table = pg.execute(
            "SELECT to_regclass('radio.harvest_plan'),to_regclass('radio.harvest_job')"
        ).fetchone()
        if jobs_table and not exists:
            raise PlanError("use a new database, not a previous harvest queue")
        if (
            not exists
            or not pg.execute(
                "SELECT 1 FROM radio.harvest_plan WHERE plan=%s FOR UPDATE", (plan,)
            ).fetchone()
        ):
            completed = {i: (r["digest"], r["legacy_id"]) for i, r in selected.items()}
            omitted = set(range(1, len(entries) + 1)) - selected.keys()
            leases.seed(pg, plan, entries, completed, omit=omitted)
            with pg.cursor() as cursor:
                cursor.executemany(
                    """UPDATE radio.harvest_job SET node=%s,attempt=%s,artifact=%s,accepted=%s
                    WHERE plan=%s AND ordinal=%s""",
                    [
                        (r["node"], r["attempt"], r["artifact"], r["accepted"], plan, i)
                        for i, r in selected.items()
                        if r["artifact"] is not None
                    ],
                )
        controls = pg.execute(
            "SELECT node,mode,hold_load FROM radio.harvest_control WHERE plan=%s FOR SHARE", (plan,)
        ).fetchall()
        jobs = pg.execute(
            """SELECT ordinal,state,node,attempt,artifact,accepted,digest,legacy_id,error,load_error
            FROM radio.harvest_job WHERE plan=%s ORDER BY ordinal FOR SHARE""",
            (plan,),
        ).fetchall()
        wanted = [tuple(selected[i][key] for key in _RECEIPT) for i in sorted(selected)]
        if controls != [("", "pause", False)] or jobs != wanted:
            raise PlanError("existing plan does not match acceptance export")
        # This optional queue column is installed only by the offline command. A
        # new attempt or a different recording in the same store must not inherit it.
        if not pg.execute("""SELECT 1 FROM pg_attribute WHERE attrelid='radio.harvest_job'::regclass
                AND attname='offline_receipt' AND NOT attisdropped""").fetchone():
            pg.execute(
                "ALTER TABLE radio.harvest_job ADD COLUMN IF NOT EXISTS offline_receipt jsonb"
            )
        pg.execute(
            f"""UPDATE radio.harvest_job j SET offline_receipt={replica.RECEIPT}
            WHERE plan=%s AND offline_receipt IS NULL""",
            (plan,),
        )
        if pg.execute(
            f"""SELECT 1 FROM radio.harvest_job j WHERE plan=%s
            AND offline_receipt IS DISTINCT FROM {replica.RECEIPT} LIMIT 1""",
            (plan,),
        ).fetchone():
            raise PlanError("existing offline receipt does not match acceptance export")
    return historical
