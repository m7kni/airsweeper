"""Recording ownership in PostgreSQL. Use an autocommit connection per coordinator."""

import hashlib
import json
import re
from dataclasses import dataclass
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS radio.harvest_plan(
 plan text PRIMARY KEY, created timestamptz NOT NULL DEFAULT now());
CREATE TABLE IF NOT EXISTS radio.harvest_scan(
 plan text REFERENCES radio.harvest_plan, ordinal int CHECK(ordinal>0),
 band bigint NOT NULL, rate_hz bigint NOT NULL, fetch_bytes bigint NOT NULL CHECK(fetch_bytes>0),
 entry jsonb, PRIMARY KEY(plan,ordinal));
CREATE TABLE IF NOT EXISTS radio.harvest_control(
 plan text REFERENCES radio.harvest_plan, node text, mode text NOT NULL CHECK(mode IN ('resume','pause','drain','stop')),
 hold_load boolean NOT NULL DEFAULT false,
 PRIMARY KEY(plan,node));
CREATE TABLE IF NOT EXISTS radio.harvest_transcript(
 event_key text PRIMARY KEY, body text NOT NULL, body_hash uuid NOT NULL);
CREATE TABLE IF NOT EXISTS radio.harvest_job(
 plan text REFERENCES radio.harvest_plan, ordinal int CHECK(ordinal>0), cost double precision NOT NULL,
 memory_mib int NOT NULL CHECK(memory_mib>0), threads int NOT NULL CHECK(threads>0),
 only_node text, resume_node text, seconds double precision NOT NULL DEFAULT 0,
 fetched bigint DEFAULT 0, published bigint DEFAULT 0, accepted timestamptz,
 state text NOT NULL CHECK(state IN ('kept','ready','running','done','error')),
 node text, attempt bigint NOT NULL DEFAULT 0, heartbeat timestamptz, expires timestamptz,
 load_error text, crashes int DEFAULT 0,
 digest text, error text, loaded timestamptz, legacy_id bigint, artifact bigint, last_loaded timestamptz,
 PRIMARY KEY(plan,ordinal),
 CHECK ((state='done')=(digest IS NOT NULL)),
 CHECK ((state='running')=(expires IS NOT NULL)));
CREATE TABLE IF NOT EXISTS radio.harvest_pass(
 plan text, ordinal int, part int CHECK(part>1), parent bigint NOT NULL,
 profile text NOT NULL, settings text NOT NULL, source text NOT NULL,
 state text NOT NULL CHECK(state IN ('ready','parent','running','done')),
 generation bigint NOT NULL DEFAULT 0, node text, expires timestamptz,
 artifact bigint, digest text, PRIMARY KEY(plan,ordinal,part),
 FOREIGN KEY(plan,ordinal) REFERENCES radio.harvest_job ON DELETE CASCADE,
 CHECK ((state='running')=(expires IS NOT NULL)),
 CHECK ((artifact IS NULL)=(digest IS NULL)));
ALTER TABLE radio.harvest_pass
 ADD COLUMN IF NOT EXISTS work_tick double precision NOT NULL DEFAULT 0,
 ADD COLUMN IF NOT EXISTS advanced_at timestamptz;
CREATE INDEX IF NOT EXISTS harvest_available ON radio.harvest_job(plan,ordinal)
 WHERE state IN ('ready','running');
CREATE INDEX IF NOT EXISTS harvest_load ON radio.harvest_job(plan,ordinal)
 WHERE state='done' AND loaded IS NULL;
"""


class PlanError(ValueError):
    """An operator-facing refusal. Never include private values or raw exception text."""


def adopt(pg, plan, completed):
    """Release incomplete reservations only after validating the entire closed snapshot."""
    with pg.transaction():
        held = {
            i
            for (i,) in pg.execute(
                "SELECT ordinal FROM radio.harvest_job WHERE plan=%s AND state='kept' FOR UPDATE",
                (plan,),
            )
        }
        if not held or completed.keys() - held:
            raise PlanError(f"unexpected snapshot ordinals {sorted(completed.keys() - held)}")
        with pg.cursor() as cur:
            cur.executemany(
                """UPDATE radio.harvest_job SET state='done',digest=%s,legacy_id=%s
                        WHERE plan=%s AND ordinal=%s""",
                [(digest, rid, plan, i) for i, (digest, rid) in completed.items()],
            )
        pg.execute(
            "UPDATE radio.harvest_job SET state='ready' WHERE plan=%s AND state='kept'", (plan,)
        )


def node_name(name):
    """Accept short operator labels only, reserving the empty string for plan control."""
    if not isinstance(name, str) or not re.fullmatch("[a-z][a-z0-9_-]{0,23}", name):
        raise PlanError("invalid node label")
    return name


def read_plan(path: Path, release: str, *, discovery=False):
    """Bind ordinal, policy and decoder release to a single queue identity."""
    return parse_plan(path.read_bytes(), release, discovery=discovery)


def parse_plan(raw: bytes, release: str, *, discovery=False):
    """Use the same bytes for queue identity and any independent export checks."""
    if not release:
        raise PlanError("missing release")
    plan = hashlib.sha256(release.encode() + b"\0" + raw).hexdigest()
    entries = [json.loads(line) for line in raw.splitlines()]
    seen = set()
    for row in entries:
        path = Path(row["metadata"])
        if "discovery" in row:
            if (
                not discovery
                or "channels" in row
                or any(row[k] <= 0 for k in ("seconds", "rate_hz", "fetch_bytes", "cost"))
            ):
                raise PlanError("invalid or unsupported discovery plan")
        elif not row["channels"]:
            raise PlanError("expected unique absolute recordings with channels")
        if not path.is_absolute() or path in seen:
            raise PlanError("expected unique absolute recordings with channels")
        seen.add(path)
        if row.get("only_node") is not None:
            node_name(row["only_node"])
        if (
            type(row["memory_mib"]) is not int
            or row["memory_mib"] < 1
            or not 1 <= row.get("sensor_workers", 1) <= 8
        ):
            raise PlanError("invalid admission settings")
    if not entries:
        raise PlanError("empty plan")
    if any(("discovery" in row) != ("discovery" in entries[0]) for row in entries):
        raise PlanError("cannot mix discovery and fixed entries")
    return plan, entries


def seed(pg, plan, entries, completed, *, nodes=None, kept=(), omit=()):
    """Install a whole plan paused. Never reset an earlier attempt or a loaded mark."""
    if any(type(i) is not int or not 1 <= i <= len(entries) or i in completed for i in kept):
        raise PlanError("invalid kept list")
    with pg.transaction():
        pg.execute(SCHEMA, prepare=False)
        pg.execute("INSERT INTO radio.harvest_plan(plan) VALUES(%s)", (plan,))
        pg.execute(
            "INSERT INTO radio.harvest_control(plan,node,mode) VALUES(%s,'','pause')", (plan,)
        )
        if entries and "discovery" in entries[0]:
            if completed or kept or omit:
                raise PlanError("discovery needs a fresh queue")
            with pg.cursor().copy("""COPY radio.harvest_scan
                 (plan,ordinal,band,rate_hz,fetch_bytes) FROM STDIN""") as scans:
                for i, row in enumerate(entries, 1):
                    scans.write_row((plan, i, row["band"], row["rate_hz"], row["fetch_bytes"]))
        with pg.cursor().copy("""COPY radio.harvest_job
         (plan,ordinal,cost,memory_mib,threads,only_node,state,digest,legacy_id,seconds)
         FROM STDIN""") as copy:
            for i, row in enumerate(entries, 1):
                if i in omit:
                    continue
                if nodes is not None:
                    _require_capacity(i, row, nodes)
                threads = row.get("sensor_workers", 1)
                digest, legacy = completed.get(i, (None, None))
                copy.write_row(
                    (
                        plan,
                        i,
                        row.get("cost", 1),
                        row["memory_mib"],
                        threads,
                        row.get("only_node"),
                        "done" if digest else "kept" if i in kept else "ready",
                        digest,
                        legacy,
                        row.get("seconds") or 0,
                    )
                )


@dataclass(frozen=True)
class Lease:
    """The attempt is a fence. A completed file may survive a lease renewal outage."""

    ordinal: int
    attempt: int
    memory: int
    threads: int


def control(pg, plan, node, mode):
    """A global hold takes precedence over a node resume and vice versa."""
    with pg.transaction():
        if not pg.execute(
            "SELECT 1 FROM radio.harvest_control WHERE plan=%s AND node='' FOR UPDATE", (plan,)
        ).fetchone():
            raise PlanError("plan has not been seeded")
        pg.execute(
            """INSERT INTO radio.harvest_control(plan,node,mode) VALUES(%s,%s,%s)
        ON CONFLICT(plan,node) DO UPDATE SET mode=excluded.mode""",
            (plan, node, mode),
        )


def mode_of(pg, plan, node):
    rows = dict(
        pg.execute(
            """SELECT node,mode FROM radio.harvest_control
        WHERE plan=%s AND node IN ('',%s) FOR SHARE""",
            (plan, node),
        )
    )
    if "" not in rows:
        raise PlanError("plan has not been seeded")
    return max(rows.values(), key=("resume", "drain", "pause", "stop").index)


def claim(pg, plan, cfg, active, *, takeover=False, discovery=False):
    """Prefer local resumes and pins for fixed plans, outstanding work for discovery."""
    node = cfg["node"]
    if len(active) >= cfg["workers"]:
        return None
    with pg.transaction():
        if mode_of(pg, plan, node) != "resume":
            return None
        join = ""
        order = "resume_node IS NULL,only_node IS NULL,cost DESC,ordinal"
        if discovery:
            join = "JOIN radio.harvest_scan s USING(plan,ordinal)"
            # Compete on total work. At equal cost free the scan dependency first.
            order = "cost DESC, s.entry IS NOT NULL, ordinal"
            if cfg.get("input"):
                # Compare reads with the largest outstanding upload, then choose
                # among uploads by expected work per byte at this destination.
                order = """CASE WHEN s.entry IS NULL THEN (
                    SELECT max(q.cost) FROM radio.harvest_job q
                    JOIN radio.harvest_scan t USING(plan,ordinal)
                    WHERE q.plan=%s AND t.entry IS NULL AND q.state='ready'
                    AND (q.only_node IS NULL OR q.only_node=%s)) ELSE cost END DESC NULLS LAST,
                    s.entry IS NOT NULL, cost/s.fetch_bytes DESC, cost DESC, ordinal"""
        row = pg.execute(
            f"""SELECT ordinal,memory_mib,threads FROM radio.harvest_job j {join}
          WHERE plan=%s AND (only_node IS NULL OR only_node=%s) AND (resume_node IS NULL OR resume_node=%s)
          AND memory_mib<=%s AND threads<=%s AND ordinal<>ALL(%s::int[]) AND
          (state='ready' OR (state='running' AND (node=%s OR %s) AND expires<=clock_timestamp()))
          ORDER BY {order}
          LIMIT 1 FOR UPDATE OF j SKIP LOCKED""",
            (
                plan,
                node,
                node,
                cfg["budget_mib"] - sum(x.memory for x in active),
                cfg["threads"] - sum(x.threads for x in active),
                [x.ordinal for x in active],
                node,
                takeover,
                *((plan, node) if discovery and cfg.get("input") else ()),
            ),
        ).fetchone()
        if row is None:
            return None
        ordinal, memory, threads = row
        attempt = pg.execute(
            """UPDATE radio.harvest_job SET state='running',
          node=%s,resume_node=NULL,attempt=attempt+1,heartbeat=clock_timestamp(),
          expires=clock_timestamp()+%s*interval '1 second',error=NULL
          WHERE plan=%s AND ordinal=%s RETURNING attempt""",
            (node, cfg["lease_seconds"], plan, ordinal),
        ).fetchone()[0]
        return Lease(ordinal, attempt, memory, threads)


def heartbeat(pg, plan, cfg, active):
    """Renew the complete set at once. Only a newer owner or an explicit release fences a late renewal."""
    if not active:
        return set()
    return set(
        pg.execute(
            """UPDATE radio.harvest_job j SET heartbeat=clock_timestamp(),
        expires=clock_timestamp()+%s*interval '1 second'
        FROM unnest(%s::int[],%s::bigint[]) AS a(n,k)
        WHERE plan=%s AND j.ordinal=a.n AND j.attempt=a.k AND node=%s
        AND state='running' RETURNING ordinal,attempt""",
            (
                cfg["lease_seconds"],
                [x.ordinal for x in active],
                [x.attempt for x in active],
                plan,
                cfg["node"],
            ),
        )
    )


def finish(
    pg,
    plan,
    node,
    ordinal,
    attempt,
    *,
    digest=None,
    error=None,
    crash=False,
    stopped=False,
    fetched=0,
    published=0,
):
    """One winner, including when the client missed the commit acknowledgement."""
    state = "done" if digest else "error" if error else "ready"
    with pg.transaction():
        updated = pg.execute(
            """UPDATE radio.harvest_job SET
            state=CASE WHEN %s AND crashes>=2 THEN 'error' ELSE %s END,
            crashes=crashes+%s,resume_node=CASE WHEN %s THEN node END,
            fetched=%s,published=%s,accepted=CASE WHEN %s THEN clock_timestamp() END,
            digest=%s,artifact=%s,error=CASE WHEN %s AND crashes>=2 THEN 'WorkerExit' ELSE %s END,expires=NULL
            WHERE plan=%s AND ordinal=%s AND node=%s AND attempt=%s
            AND state='running'""",
            (
                crash,
                state,
                int(crash),
                stopped,
                fetched,
                published,
                bool(digest),
                digest,
                attempt if digest else None,
                crash,
                error,
                plan,
                ordinal,
                node,
                attempt,
            ),
        )
        if updated.rowcount:
            return True
        if not digest:
            return False
        return bool(
            pg.execute(
                """SELECT 1 FROM radio.harvest_job WHERE plan=%s
            AND ordinal=%s AND state='done' AND node=%s AND artifact=%s AND digest=%s""",
                (plan, ordinal, node, attempt, digest),
            ).fetchone()
        )


def recover(pg, plan, node, ordinal, attempt, digest, **sizes):
    """The attempt stays valid through an outage unless ownership changed."""
    return finish(pg, plan, node, ordinal, attempt, digest=digest, **sizes)


def retry_publish(pg, plan, node, lease):
    """Count a killed publisher without invalidating the sealed attempt."""
    return bool(
        pg.execute(
            """UPDATE radio.harvest_job SET crashes=crashes+1 WHERE plan=%s AND ordinal=%s
           AND node=%s AND attempt=%s AND state='running' AND crashes<2""",
            (plan, lease.ordinal, node, lease.attempt),
        ).rowcount
    )


def release(pg, plan, node):
    """Fence a dead node without counting a crash."""
    with pg.transaction():
        released = pg.execute(
            """UPDATE radio.harvest_job SET state='ready',expires=NULL,resume_node=NULL,node=NULL,
            heartbeat=NULL,accepted=NULL,fetched=0,published=0,error=NULL,load_error=NULL,
            digest=NULL,artifact=NULL,loaded=NULL,legacy_id=NULL
        WHERE plan=%s AND node=%s AND (state='running' OR resume_node IS NOT NULL)""",
            (plan, node),
        ).rowcount
        if pg.execute("SELECT to_regclass('radio.harvest_pass')").fetchone()[0]:
            pg.execute(
                """UPDATE radio.harvest_pass SET state='ready',node=NULL,expires=NULL
                WHERE plan=%s AND node=%s AND state='running'""",
                (plan, node),
            )
        return released


def reject(pg, plan, node, ordinal):
    """A replacement gets the same source identity. Its predecessor stays sealed."""
    if bool(ordinal) == bool(node):
        raise PlanError("choose either --ordinal or --node")
    with pg.transaction():
        rejected = pg.execute(
            """UPDATE radio.harvest_job SET state='ready',node=NULL,digest=NULL,artifact=NULL,
            loaded=NULL,load_error=NULL,crashes=0,resume_node=NULL,heartbeat=NULL,
            accepted=NULL,fetched=0,published=0,error=NULL WHERE plan=%s AND state='done'
            AND legacy_id IS NULL AND (ordinal=%s OR node=%s) RETURNING ordinal""",
            (plan, ordinal, node),
        ).fetchall()
        if rejected and pg.execute("SELECT to_regclass('radio.harvest_pass')").fetchone()[0]:
            pg.execute(
                "DELETE FROM radio.harvest_pass WHERE plan=%s AND ordinal=ANY(%s::int[])",
                (plan, [i for (i,) in rejected]),
            )
        return len(rejected)


def hold(pg, plan, node, enabled):
    with pg.transaction():
        if not pg.execute(
            "SELECT 1 FROM radio.harvest_control WHERE plan=%s AND node='' FOR UPDATE", (plan,)
        ).fetchone():
            raise PlanError("unknown plan")
        pg.execute(
            """INSERT INTO radio.harvest_control(plan,node,mode,hold_load)
            VALUES(%s,%s,'resume',%s) ON CONFLICT(plan,node) DO UPDATE SET hold_load=excluded.hold_load""",
            (plan, node, enabled),
        )


def capacity(row, nodes):
    return any(
        (row.get("only_node") is None or row["only_node"] == name)
        and row["memory_mib"] <= limits["budget_mib"]
        and row.get("sensor_workers", 1) <= limits["threads"]
        for name, limits in nodes.items()
    )


def _require_capacity(ordinal, row, nodes):
    if row["memory_mib"] <= 0:
        raise PlanError(f"invalid memory estimate at ordinal {ordinal}")
    if not capacity(row, nodes):
        threads = row.get("sensor_workers", 1)
        pin = " on the pinned node" if row.get("only_node") is not None else ""
        raise PlanError(
            f"no eligible node at ordinal {ordinal}: needs {row['memory_mib']} MiB and "
            f"{threads} thread{'s' if threads != 1 else ''}{pin}. Check the node limits."
        )


def retry(pg, plan, ordinal, nodes, *, node=None, memory=None):
    with pg.transaction():
        row = pg.execute(
            """SELECT memory_mib,threads,only_node,error FROM radio.harvest_job
                        WHERE plan=%s AND ordinal=%s AND state='error' FOR UPDATE""",
            (plan, ordinal),
        ).fetchone()
        if not row or (row[2] and node and row[2] != node):
            raise PlanError("recording unavailable")
        if row[3] == "MemoryKill" and not node and (memory is None or memory <= row[0]):
            raise PlanError("raise the memory estimate or select a node")
        target = {
            "memory_mib": memory if memory is not None else row[0],
            "sensor_workers": row[1],
            "only_node": node or row[2],
        }
        _require_capacity(ordinal, target, nodes)
        pg.execute(
            """UPDATE radio.harvest_job SET state='ready',error=NULL,crashes=0,memory_mib=%s,only_node=%s
                    WHERE plan=%s AND ordinal=%s""",
            (target["memory_mib"], target["only_node"], plan, ordinal),
        )


def metrics(pg, plan, node):
    values = pg.execute(
        """SELECT coalesce(sum(seconds) FILTER (WHERE state='done' AND node=%s),0),
        coalesce(sum(seconds),0),count(*) FILTER(WHERE node=%s AND (state='error' OR load_error IS NOT NULL)),
        coalesce(sum(crashes) FILTER(WHERE node=%s),0),
        count(*) FILTER(WHERE node=%s AND expires<=now()),
        coalesce(extract(epoch FROM now()-min(heartbeat) FILTER(WHERE node=%s AND state='running')),0),
        coalesce(sum(fetched) FILTER(WHERE node=%s),0),coalesce(sum(published) FILTER(WHERE node=%s),0),
        coalesce(extract(epoch FROM now()-min(accepted) FILTER(WHERE node=%s AND state='done' AND loaded IS NULL)),0)
        FROM radio.harvest_job WHERE plan=%s""",
        (node,) * 8 + (plan,),
    ).fetchone()
    return dict(
        zip(
            (
                "seconds_done",
                "seconds_total",
                "errors",
                "crashes",
                "expired",
                "heartbeat_age",
                "fetched",
                "published",
                "load_delay",
            ),
            map(float, values),
            strict=True,
        )
    )


def counts(pg, plan):
    """Return queue totals without input names or decoded content."""
    return dict(
        pg.execute(
            """SELECT state,count(*) FROM radio.harvest_job
      WHERE plan=%s GROUP BY state UNION ALL SELECT 'loaded',count(*) FROM radio.harvest_job
      WHERE plan=%s AND loaded IS NOT NULL""",
            (plan, plan),
        )
    )
