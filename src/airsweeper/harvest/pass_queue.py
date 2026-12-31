"""Short, fenced reservations under the recording lease. Only supervisors use SQL."""

import hashlib
import json
import math
from dataclasses import dataclass

from . import leases, progress


@dataclass(frozen=True)
class Helper(leases.Lease):
    """An attempt is the parent fence; generation fences this pass alone."""

    part: int
    generation: int
    source: str
    settings: str


@dataclass(frozen=True)
class Sample:
    """Compare ticks only within one helper lifetime, never across node clocks."""

    part: int
    generation: int
    tick: float
    age: float | None


def profile(cfg):
    return hashlib.sha256(
        json.dumps(
            [cfg["release"], cfg.get("env", {}), cfg.get("processor")], sort_keys=True
        ).encode()
    ).hexdigest()


def coordinate(pg, plan, cfg, lease, root):
    """The parent takes the next bank in order, helpers take banks from the end."""
    ask = progress.read(root / "request.json")
    if not ask or progress.read(root / "answer.json").get("part") == ask["part"]:
        return
    i = ask["part"]
    identity = (plan, lease.ordinal, lease.attempt)
    with pg.transaction():
        if not pg.execute(
            """SELECT 1 FROM radio.harvest_job WHERE plan=%s AND ordinal=%s
                AND attempt=%s AND node=%s AND state='running' FOR SHARE""",
            (*identity, cfg["node"]),
        ).fetchone():
            return
        if i == 2:
            # Preserve verified helper receipts across parent restarts. A local
            # checkpoint wins too. Never adopt an unfinished helper's lease.
            pg.execute(
                """INSERT INTO radio.harvest_pass AS p
                (plan,ordinal,parent,part,profile,settings,source,advanced_at,state)
                SELECT %s,%s,%s,n,%s,%s,%s,CASE WHEN n=2 AND NOT n=ANY(%s::int[]) THEN clock_timestamp() END,
                    CASE WHEN n=ANY(%s::int[]) THEN 'done'
                    WHEN n=2 THEN 'parent' ELSE 'ready' END FROM generate_series(2,%s::int) n
                ON CONFLICT(plan,ordinal,part) DO UPDATE SET parent=excluded.parent,
                node=NULL,expires=NULL,advanced_at=excluded.advanced_at,work_tick=0,
                state=CASE WHEN p.digest IS NOT NULL THEN 'done' ELSE excluded.state END
                WHERE p.parent<>excluded.parent AND p.settings=excluded.settings AND p.source=excluded.source
                    AND p.profile=excluded.profile""",
                (
                    *identity,
                    profile(cfg),
                    ask["settings"],
                    ask["source"],
                    ask["saved"],
                    ask["saved"],
                    ask["total"],
                ),
            )
            count = pg.execute(
                """SELECT count(*) FROM radio.harvest_pass WHERE plan=%s AND ordinal=%s
                AND parent=%s""",
                identity,
            ).fetchone()[0]
            if count != ask["total"] - 1:
                progress.write(root / "answer.json", {"part": i, "error": True})
                return
        else:
            pg.execute(
                """UPDATE radio.harvest_pass SET state='done',advanced_at=clock_timestamp() WHERE plan=%s AND ordinal=%s
                AND parent=%s AND part=%s AND state='parent' """,
                (*identity, i - 1),
            )
        row = pg.execute(
            """SELECT state,expires>clock_timestamp(),artifact,generation,digest,work_tick,
                extract(epoch FROM clock_timestamp()-advanced_at)::float8,
                NOT EXISTS (SELECT 1 FROM radio.harvest_control c WHERE c.plan=p.plan
                    AND c.node IN ('',p.node) AND c.mode IN ('pause','stop'))
            FROM radio.harvest_pass p WHERE plan=%s AND ordinal=%s AND parent=%s AND part=%s
            FOR UPDATE OF p""",
            (*identity, i),
        ).fetchone()
        if not row:
            return
        if row[0] == "running" and row[1]:
            return Sample(i, row[3], row[5], row[6]) if row[7] else None
        if row[0] != "done":
            pg.execute(
                """UPDATE radio.harvest_pass SET state='parent',node=NULL,expires=NULL
                WHERE plan=%s AND ordinal=%s AND parent=%s AND part=%s""",
                (*identity, i),
            )
    progress.write(
        root / "answer.json",
        {"part": i, "artifact": row[2], "generation": row[3], "digest": row[4]},
    )


def claim(pg, plan, cfg, active, takeover):
    """Charge a full worker, including its sensor threads and resident bank."""
    if len(active) >= cfg["workers"] or cfg.get("processor"):
        return None
    node = cfg["node"]
    with pg.transaction():
        if leases.mode_of(pg, plan, node) != "resume":
            return None
        row = pg.execute(
            """SELECT p.ordinal,p.parent,j.memory_mib,j.threads,p.part,p.source,p.settings
            FROM radio.harvest_pass p JOIN radio.harvest_job j USING(plan,ordinal)
            WHERE p.plan=%s AND j.state='running' AND p.parent=j.attempt AND j.expires>clock_timestamp()
            AND (j.only_node IS NULL OR j.only_node=%s) AND p.profile=%s
            AND j.memory_mib<=%s AND j.threads<=%s
            AND (p.state='ready' OR (p.state='running' AND (p.node=%s OR %s) AND p.expires<=clock_timestamp()))
            ORDER BY (SELECT count(*) FROM radio.harvest_pass q WHERE q.plan=p.plan
                AND q.ordinal=p.ordinal AND q.state<>'done') DESC,p.ordinal,p.part DESC
            LIMIT 1 FOR SHARE OF j SKIP LOCKED FOR UPDATE OF p SKIP LOCKED""",
            (
                plan,
                node,
                profile(cfg),
                cfg["budget_mib"] - sum(x.memory for x in active),
                cfg["threads"] - sum(x.threads for x in active),
                node,
                takeover,
            ),
        ).fetchone()
        if not row:
            return None
        generation = pg.execute(
            """UPDATE radio.harvest_pass SET generation=generation+1,
            state='running',node=%s,expires=clock_timestamp()+%s*interval '1 second',
            work_tick=0,advanced_at=NULL
            WHERE plan=%s AND ordinal=%s AND part=%s RETURNING generation""",
            (node, cfg["lease_seconds"], plan, row[0], row[4]),
        ).fetchone()[0]
        return Helper(*row[:5], generation, *row[5:])


def settle(pg, plan, cfg, lease, *, renew=False, digest=None, tick=0.0):
    """A failed helper returns its bank to the parent, not an unbounded retry loop."""
    # A late renewal can retain ownership but must not revive stale progress.
    if not renew or not math.isfinite(tick) or tick <= 0:
        tick = 0.0
    with pg.transaction():
        if not pg.execute(
            """SELECT 1 FROM radio.harvest_job WHERE plan=%s AND ordinal=%s
                AND attempt=%s AND state='running' FOR SHARE""",
            (plan, lease.ordinal, lease.attempt),
        ).fetchone():
            return False
        return bool(
            pg.execute(
                """UPDATE radio.harvest_pass SET state=%s,
            advanced_at=CASE WHEN %s THEN clock_timestamp() WHEN expires<=clock_timestamp() THEN NULL
                WHEN %s>work_tick THEN clock_timestamp() ELSE advanced_at END,
            work_tick=greatest(work_tick,%s),
            expires=CASE WHEN %s THEN clock_timestamp()+%s*interval '1 second' END,
            artifact=%s,digest=%s WHERE plan=%s AND ordinal=%s AND parent=%s AND part=%s
            AND generation=%s AND node=%s AND state='running' """,
                (
                    "running" if renew else "done" if digest else "parent",
                    bool(digest) and not renew,
                    tick,
                    tick,
                    renew,
                    cfg["lease_seconds"],
                    lease.attempt if digest else None,
                    digest,
                    plan,
                    lease.ordinal,
                    lease.attempt,
                    lease.part,
                    lease.generation,
                    cfg["node"],
                ),
            ).rowcount
        )


def rejected(pg, plan, cfg, lease, digest):
    """Lock both fences until unlink. Missing, locked or adopted rows prove nothing."""
    row = pg.execute(
        """SELECT j.attempt,j.state,p.parent,p.generation,p.state,p.node,p.artifact,p.digest
        FROM radio.harvest_job j JOIN radio.harvest_pass p USING(plan,ordinal)
        WHERE plan=%s AND ordinal=%s AND p.part=%s AND p.profile=%s AND p.source=%s AND p.settings=%s
        FOR UPDATE OF j,p SKIP LOCKED""",
        (plan, lease.ordinal, lease.part, profile(cfg), lease.source, lease.settings),
    ).fetchone()
    if not row:
        return False
    attempt, state, parent, generation, status, node, artifact, winner = row
    if not attempt >= parent >= lease.attempt or generation < lease.generation:
        return False
    if digest == winner or (artifact == lease.attempt and generation == lease.generation):
        return False
    if generation == lease.generation and node not in (None, cfg["node"]):
        return False
    return (
        attempt > lease.attempt
        or state != "running"
        or generation > lease.generation
        or status != "running"
    )


def remaining(pg, plan):
    """Reserve one share of each recording's cost for its join and publication."""
    return pg.execute(
        """SELECT coalesce(sum(j.cost*coalesce((p.left_count+1.)/(p.total+2.),1)),0),
        coalesce(sum(p.left_count),0)::bigint FROM radio.harvest_job j LEFT JOIN
        (SELECT ordinal,parent,count(*) total,count(*) FILTER(WHERE state<>'done') left_count
         FROM radio.harvest_pass WHERE plan=%s GROUP BY ordinal,parent) p
        ON p.ordinal=j.ordinal AND p.parent=j.attempt WHERE j.plan=%s AND j.state<>'done' """,
        (plan, plan),
    ).fetchone()
