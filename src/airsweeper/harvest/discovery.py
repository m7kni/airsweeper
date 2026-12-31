"""Extend a running queue without changing the manifest or its ordinal identities."""

import json

from . import leases


def work(pg, plan, ordinal, row):
    """Resolve the frozen read after claiming, not from a supervisor's startup snapshot."""
    if "discovery" not in row:
        return row
    (entry,) = pg.execute(
        "SELECT entry FROM radio.harvest_scan WHERE plan=%s AND ordinal=%s", (plan, ordinal)
    ).fetchone()
    if entry is None:
        return row
    if not entry:
        raise leases.PlanError("no eligible channels")
    return {k: v for k, v in row.items() if k != "discovery"} | _selection(entry)


def _selection(entry):
    # The manifest alone supplies private paths, policy and worker overrides.
    return {
        key: entry[key]
        for key in ("channels", "cost", "memory_mib", "seconds", "passes")
        if key in entry
    }


def complete(pg, plan, cfg, lease, entry):
    """Only the current attempt may release a recording or report it empty."""
    node = cfg["node"]
    key = plan, lease.ordinal
    with pg.transaction():
        # Serialise short updates of the same band's estimates, never the scans.
        pg.execute("SELECT plan FROM radio.harvest_plan WHERE plan=%s FOR UPDATE", (plan,))
        job = pg.execute(
            """SELECT only_node,threads FROM radio.harvest_job
            WHERE plan=%s AND ordinal=%s AND state='running' AND node=%s AND attempt=%s
            FOR UPDATE""",
            (*key, node, lease.attempt),
        ).fetchone()
        if not job:
            return False
        scan = pg.execute(
            """UPDATE radio.harvest_scan SET entry=%s::jsonb
            WHERE plan=%s AND ordinal=%s AND entry IS NULL RETURNING band""",
            (json.dumps(_selection(entry), allow_nan=False), *key),
        ).fetchone()
        if not scan:
            return False
        if entry:
            pin = node if cfg.get("input") else job[0]
            target = dict(entry, only_node=pin, sensor_workers=job[1])
            fits = leases.capacity(target, cfg.get("nodes", {node: cfg}))
            pg.execute(
                """UPDATE radio.harvest_job SET state=%s,error=%s,only_node=%s,
                cost=%s,memory_mib=%s,expires=NULL,node=NULL,heartbeat=NULL,crashes=0
                WHERE plan=%s AND ordinal=%s""",
                (
                    "ready" if fits else "error",
                    None if fits else "ReadCapacity",
                    pin,
                    entry["cost"],
                    entry["memory_mib"],
                    *key,
                ),
            )
        else:
            # As in a one-piece plan, absence of channels means no read or load.
            pg.execute("DELETE FROM radio.harvest_job WHERE plan=%s AND ordinal=%s", key)
        pg.execute(
            """WITH history AS (
              SELECT avg(coalesce((entry->>'cost')::float8/(entry->>'seconds')::float8,0)) AS factor
              FROM radio.harvest_scan WHERE plan=%s AND band=%s AND entry IS NOT NULL)
            UPDATE radio.harvest_job j SET cost=j.seconds*(s.rate_hz/1000000.0 + history.factor)
            FROM radio.harvest_scan s,history WHERE s.plan=%s AND s.band=%s AND s.entry IS NULL
              AND j.plan=s.plan AND j.ordinal=s.ordinal AND j.state='ready'""",
            (plan, scan[0], plan, scan[0]),
        )
        return True


def pending(pg, plan):
    """Show estimates and destinations without printing private paths or channels."""
    return [
        {"ordinal": ordinal, "cost": cost, "state": state, "node": node}
        for ordinal, cost, state, node in pg.execute(
            """SELECT ordinal,cost,state,coalesce(node,only_node) FROM radio.harvest_job
            JOIN radio.harvest_scan USING(plan,ordinal)
            WHERE plan=%s AND entry IS NULL ORDER BY cost DESC,ordinal""",
            (plan,),
        )
    ]
