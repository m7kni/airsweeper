"""Load sealed recordings into PostgreSQL and top up those loaded by an earlier release."""

import hashlib
import sqlite3
import sys
import time
from contextlib import nullcontext
from pathlib import Path

from airsweeper import listen_search, listen_store
from airsweeper.listen_conversations import rebuild

from . import bundles, evidence
from .leases import PlanError

TRUST = """NOT EXISTS(SELECT FROM radio.harvest_control c WHERE c.plan=j.plan AND c.node=j.node AND c.hold_load)"""
SOURCE = "encode(sha256(convert_to('recording:'||j.plan||':'||j.ordinal,'UTF8')),'hex')"
RECEIPT = "jsonb_build_array(j.plan,j.ordinal,j.digest,j.artifact,j.legacy_id,j.attempt)"


def without_observations(db):
    """Only a completely absent relation identifies an older source layout."""
    return not db.execute(
        "SELECT 1 FROM sqlite_schema WHERE name='call_observations' COLLATE NOCASE"
    ).fetchone()


def initialise(pg):
    """Choose the recording-local index only on an empty, dedicated replica."""
    # Keep the ledger and physical layout atomic if an old replica is refused.
    with pg.transaction():
        listen_search.initialise(pg)
        _dedicated(pg)
        evidence.migrate(pg)
        pg.execute("CALL radio.install_monthly()")
        pg.execute("CALL radio.install_monthly_lookups()")


def _dedicated(pg):
    with pg.transaction():
        pg.execute("SELECT pg_advisory_xact_lock(119323301)")
        if pg.execute("SELECT to_regclass('radio.harvest_source')").fetchone()[0]:
            return
        if pg.execute(
            "SELECT EXISTS(SELECT FROM event) OR EXISTS(SELECT FROM import_source)"
        ).fetchone()[0]:
            raise PlanError("need a dedicated empty replica")
        if pg.execute("SELECT to_regclass('radio.event_uid')").fetchone()[0]:
            pg.execute("DROP INDEX event_uid")
            pg.execute("CREATE UNIQUE INDEX event_uid ON event(recording_id,uid)")
        else:
            pg.execute(
                listen_search._sql("indexes").replace(
                    "event_uid ON event(uid)", "event_uid ON event(recording_id,uid)"
                ),
                prepare=False,
            )
        pg.execute("""CREATE TABLE harvest_source(source text PRIMARY KEY,
           recording_id int UNIQUE NOT NULL REFERENCES recording ON DELETE CASCADE,digest text NOT NULL)""")


def _offline(pg, plan):
    """Only the offline acceptance command installs receipts on a paused plan."""
    if (
        not plan
        or not pg.execute("""SELECT 1 FROM pg_attribute
            WHERE attrelid=to_regclass('radio.harvest_job')
            AND attname='offline_receipt' AND NOT attisdropped""").fetchone()
    ):
        return False
    return bool(
        pg.execute(
            "SELECT 1 FROM radio.harvest_job WHERE plan=%s AND offline_receipt IS NOT NULL LIMIT 1",
            (plan,),
        ).fetchone()
    )


def _check_copies(pg, *, apply=False):
    from .mark_copies import correct

    marked = confirmed = 0
    if apply:
        marked = sum(map(len, correct(pg, apply=True).values()))
        confirmed = sum(map(len, correct(pg, apply=True, clear=True).values()))
    for clear in (False, True):
        if correct(pg, clear=clear):
            raise PlanError("pending copy decisions; repeat the offline load")
    return marked, confirmed


def _loaded(pg, plan, scan_count):
    jobs, complete = pg.execute(
        """SELECT count(*),bool_and(state='done' AND loaded IS NOT NULL AND load_error IS NULL)
        FROM radio.harvest_job WHERE plan=%s""",
        (plan,),
    ).fetchone()
    if jobs and not complete:
        return False
    if not pg.execute("SELECT to_regclass('radio.harvest_scan')").fetchone()[0]:
        return scan_count is None and jobs > 0

    # Discovery removes the job only for a successful scan with no channels.
    # Account for every ordinal, including an entirely silent manifest. A NULL
    # selection is still pending, not an omission.
    scans, last, matched, settled = pg.execute(
        """SELECT count(*),max(s.ordinal),count(j.ordinal),
            bool_and(s.entry IS NOT NULL AND (s.entry='{}'::jsonb)=(j.ordinal IS NULL))
        FROM radio.harvest_scan s LEFT JOIN radio.harvest_job j USING(plan,ordinal)
        WHERE s.plan=%s""",
        (plan,),
    ).fetchone()
    if not scans:
        return scan_count is None and jobs > 0
    return settled and matched == jobs and scans == last and scan_count in (None, scans)


def refresh(pg, plan, *, final=False, rollup=False, scan_count=None):
    """Group live calls and refresh hourly counts at finalisation or a move batch boundary."""
    initialise(pg)
    with pg.transaction():
        pg.execute("SELECT pg_advisory_xact_lock(119323301)")
        if _offline(pg, plan):
            _check_copies(pg)
        if final or rollup:
            if final and not _loaded(pg, plan, scan_count):
                raise PlanError("finish loading this plan first")
            if evidence.outdated(pg):
                # Recordings from an earlier release have no counts of their own yet.
                pg.execute("""DELETE FROM activity_hour;
                     INSERT INTO activity_hour(hour,protocol_id,freq_mhz,kind,events,seconds) SELECT date_trunc('hour',t),protocol_id,
                     (freq_hz/1000000)::smallint,kind,count(*),coalesce(sum(seconds),0)
                     FROM event GROUP BY 1,2,3,4""")
            else:
                evidence.rollup(pg)
        rebuild(pg, replica=True)


def check_legacy_privacy(path):
    """Check the loader's private store rules before reading a closed store."""
    try:
        listen_store.check_private(path)
    except (OSError, ValueError) as exc:
        raise PlanError(
            "run as the store owner or use a private copy you own (folder 0700, file 0600)"
        ) from exc


def _check_layout(path):
    """Validate a sealed source before either a load or a release move."""
    # All supported harvests share these tables, but not conversation tables or
    # indexes. The general listen importer also accepts stores without coverage.
    required = {
        "runs",
        "recordings",
        "recording_identity",
        "messages",
        "calls",
        "positions",
        "observations",
        "decoder_passes",
        "harvest_format",
        "indexed_input",
        "work",
        "result",
        "intervals",
        "metadata_only",
        "amateur_rejections",
        "packet_checks",
    }
    try:
        with bundles.immutable(path) as db:
            tables = {
                name for (name,) in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")
            }
            if (
                db.execute("PRAGMA user_version").fetchone() != (2,)
                or not required <= tables
                or db.execute("SELECT version FROM harvest_format").fetchall() != [(1,)]
            ):
                raise PlanError(f"{path.name}: unsupported harvest layout")
            return without_observations(db)
    except sqlite3.DatabaseError as exc:
        raise PlanError(f"{path.name}: unreadable harvest layout") from exc


def clips(pg, plan, path):
    """A closed single-node clip store is a separate replayable source for this plan."""
    initialise(pg)
    digest = bundles.sha(path)
    with bundles.immutable(path) as db:
        if db.execute("SELECT 1 FROM work WHERE state!='done'").fetchone() or db.execute(
            "pragma quick_check"
        ).fetchall() != [("ok",)]:
            raise PlanError("unfinished clip store")
        for (rid,) in db.execute("SELECT id FROM recordings ORDER BY id"):
            source = hashlib.sha256(f"clips:{plan}:{rid}".encode()).hexdigest()
            listen_search.sync(pg, path, recording=rid, owner=source, part="events", digest=digest)


def _jobs(pg, plan, ordinal):
    """Offer unloaded results first, then loaded ones that an earlier release left incomplete.

    Asking again after each recording lets a new result overtake a long top-up.
    """
    tried = []
    while row := pg.execute(
        f"""SELECT j.ordinal,j.digest,j.artifact,j.legacy_id,j.loaded IS NOT NULL
        FROM radio.harvest_job j LEFT JOIN harvest_source s ON s.source={SOURCE}
        WHERE j.plan=%s AND j.state='done' AND (%s::int IS NULL OR j.ordinal=%s) AND {TRUST}
        AND (j.loaded IS NULL OR coalesce(s.loader,1)<%s) AND j.ordinal<>ALL(%s::int[])
        ORDER BY j.loaded IS NOT NULL,j.legacy_id IS NULL,j.ordinal LIMIT 1""",
        (plan, ordinal, ordinal, evidence.LOADER, tried),
    ).fetchone():
        tried.append(row[0])
        yield row


def sidecars(results):
    """The small files beside each result, given as its folder and accepted digest.

    Arithmetic comes from the first result, like the other settings of a moved recording.
    """
    data, checks = {}, []
    for folder, digest in results:
        arithmetic, found = bundles.sidecars(folder, digest)
        data.setdefault("arithmetic", arithmetic)
        checks += found
    return {**data, "checks": checks} if checks else data


def consume(pg, cfg, plan, legacy, load, ordinal=None):
    """Publish an offline batch only after both copy passes and their checks."""
    if load:
        initialise(pg)
    offline = load and _offline(pg, plan)
    # Individual recordings still use savepoints. No other connection can read
    # restored calls or their media references between import and verification.
    with pg.transaction() if offline else nullcontext():
        if offline:
            pg.execute("SELECT pg_advisory_xact_lock(119323301)")
        checked, failed, updated = _consume(pg, cfg, plan, legacy, load, ordinal, offline)
        corrections = _check_copies(pg, apply=True) if offline else None
    if corrections is not None:
        print("copies marked", corrections[0], "confirmed", corrections[1])
    print("loaded" if load else "verified", checked, "failed", failed, flush=True)
    if updated:
        print("topped up", updated)


def _consume(pg, cfg, plan, legacy, load, ordinal, offline):
    snapshot = None
    checked = failed = updated = 0
    grouped = time.monotonic()
    if load:
        results = _jobs(pg, plan, ordinal)
    else:
        results = pg.execute(
            """SELECT ordinal,digest,artifact,legacy_id,false FROM radio.harvest_job
           WHERE plan=%s AND state='done' AND (%s::int IS NULL OR ordinal=%s)
           ORDER BY legacy_id IS NULL,ordinal""",
            (plan, ordinal, ordinal),
        ).fetchall()
        if ordinal and not results:
            raise PlanError("no completed result")
    for i, digest, artifact, rid, topup in results:
        # Identify the accepted file, never a temporary copy or a private directory.
        label = f"{i}/{artifact}/harvest.db" if rid is None else "--legacy"
        try:
            if rid is not None:
                if not legacy:
                    raise PlanError("provide the frozen legacy store with --legacy")
                source = legacy.absolute()
                check_legacy_privacy(source)
                label = f"--legacy {source.name!r}"
                if snapshot is None:
                    snapshot = bundles.sha(source)
                if digest != snapshot:
                    raise PlanError("legacy store changed")
            else:
                folder = Path(cfg["results"]) / plan / str(i) / str(artifact)
                if not load:
                    bundles.verify(folder, digest)
                source = folder / "harvest.db"
            if load:
                spool = Path(cfg["spool"]) if cfg.get("spool") else None
                if spool:
                    spool.mkdir(mode=0o700, parents=True, exist_ok=True)
                context = (
                    nullcontext(source)
                    if rid is not None
                    else bundles.private_copy(folder, digest, spool, cfg.get("floor_bytes", 0))
                )
                with context as local, pg.transaction():
                    # Ordinary queues have no offline_receipt column. Read it only
                    # from the locked job and recheck both file selectors too.
                    job = pg.execute(
                        f"""SELECT to_jsonb(j)->'offline_receipt' = {RECEIPT}
                       FROM radio.harvest_job j WHERE plan=%s AND ordinal=%s
                       AND state='done' AND digest=%s AND (loaded IS NOT NULL)=%s AND {TRUST}
                       AND artifact IS NOT DISTINCT FROM %s::bigint
                       AND legacy_id IS NOT DISTINCT FROM %s::bigint FOR UPDATE""",
                        (plan, i, digest, topup, artifact, rid),
                    ).fetchone()
                    if not job:
                        continue
                    if job[0] and not offline:
                        raise PlanError("offline import started; repeat the load")
                    old_layout = _check_layout(local)
                    key = hashlib.sha256(f"recording:{plan}:{i}".encode()).hexdigest()
                    if topup:
                        # Another loader may have topped this up between selection and the
                        # job lock. Recheck under the same lock as sync before marking it.
                        pg.execute("SELECT pg_advisory_xact_lock(119323301)")
                        current = pg.execute(
                            """SELECT 1 FROM radio.harvest_source
                            WHERE source=%s AND digest=%s AND loader>=%s""",
                            (key, digest, evidence.LOADER),
                        ).fetchone()
                        if current:
                            continue
                    listen_search.sync(
                        pg,
                        local,
                        recording=rid,
                        owner=key,
                        part="events",
                        digest=digest,
                        sidecars=sidecars([(folder, digest)] if rid is None else []),
                        historical=old_layout and job[0] is True,
                    )
                    pg.execute(
                        """UPDATE radio.harvest_job SET loaded=coalesce(loaded,statement_timestamp()),
                        last_loaded=statement_timestamp(),load_error=NULL WHERE plan=%s AND ordinal=%s""",
                        (plan, i),
                    )
            if topup:
                updated += 1
            else:
                checked += 1
        except Exception as exc:
            if not load:
                raise
            # Public CLI refusals retain their previous class token in status.
            error = "ValueError" if type(exc) is PlanError else type(exc).__name__
            reason = str(exc) if type(exc) is PlanError else error
            print(f"Cannot load {label}: {reason}", file=sys.stderr)
            # A failed top-up keeps its loaded mark, because its calls and messages are still there.
            pg.execute(
                """UPDATE radio.harvest_job SET load_error=%s WHERE plan=%s AND ordinal=%s
                         AND digest=%s AND (loaded IS NOT NULL)=%s""",
                (error, plan, i, digest, topup),
            )
            failed += 1
        if load and not offline and time.monotonic() - grouped >= 3600:
            refresh(pg, plan)
            grouped = time.monotonic()
    return checked, failed, updated


def compare(pg, cfg, plan, legacy, clips_path):
    """Read the sealed stores again and compare every kind for each independent source."""
    initialise(pg)

    historical = 0

    def check(path, rid, key):
        nonlocal historical
        with bundles.immutable(path) as db:
            expected = tuple(
                db.execute(f"SELECT count(*) FROM {table} WHERE recording=?", (rid,)).fetchone()[0]
                for table in ("calls", "messages", "observations")
            )
        actual = pg.execute(
            """SELECT count(*) FILTER(WHERE e.kind='call'),count(*) FILTER(WHERE e.kind IN ('message','frame')),
            count(*) FILTER(WHERE e.kind='signal')
            +(SELECT count(*) FROM burst b WHERE b.recording_id=i.recording_id),i.loader,
            (SELECT setup->'clip_repeats' FROM recording WHERE id=i.recording_id),
            count(c.historical_reason)
           FROM harvest_source i LEFT JOIN event e USING(recording_id)
           LEFT JOIN call c ON c.event_id=e.id AND e.kind='call' WHERE i.source=%s
           GROUP BY i.source,i.recording_id,i.loader""",
            (hashlib.sha256(key.encode()).hexdigest(),),
        ).fetchone()
        if actual and actual[3] < evidence.LOADER:
            raise PlanError("run load again to top up this recording")
        if actual and actual[4]:
            expected = tuple(n - repeated for n, repeated in zip(expected, actual[4], strict=True))
        if not actual or actual[:3] != expected:
            raise PlanError("recording totals differ")
        historical += actual[5]
        return expected

    totals = [0, 0, 0]
    prior = None
    for i, digest, artifact, rid in pg.execute(
        """SELECT ordinal,digest,artifact,legacy_id FROM radio.harvest_job WHERE plan=%s ORDER BY ordinal""",
        (plan,),
    ).fetchall():
        if digest is None:
            raise PlanError("finish loading this plan first")
        if rid is not None:
            if prior is None:
                prior = bundles.sha(legacy)
            if digest != prior:
                raise PlanError("wrong snapshot")
            context = nullcontext(legacy)
        else:
            folder = Path(cfg["results"]) / plan / str(i) / str(artifact)
            context = bundles.private_copy(folder, digest, cfg["spool"], cfg["floor_bytes"])
        with context as local:
            values = check(local, rid or 1, f"recording:{plan}:{i}")
            totals = [a + b for a, b in zip(totals, values, strict=True)]
    if clips_path:
        with bundles.immutable(clips_path) as db:
            for (rid,) in db.execute("SELECT id FROM recordings"):
                values = check(clips_path, rid, f"clips:{plan}:{rid}")
                totals = [a + b for a, b in zip(totals, values, strict=True)]
    print("calls", totals[0], "messages", totals[1], "signals", totals[2])
    print("historical calls", historical)
