"""Read bounded plan and node summaries. Never select a recording or a result."""

import time
from collections import Counter

from airsweeper import job_snapshots

from . import leases


def supports_passes(pg):
    """Older queues can still report files without a seed or schema change."""
    return pg.execute("""SELECT count(*)=2 FROM pg_attribute
        WHERE attrelid=to_regclass('radio.harvest_pass') AND NOT attisdropped
        AND attname IN ('work_tick','advanced_at')""").fetchone()[0]


def _passes(pg, plan):
    # Part one is complete by the time the parent publishes its first request.
    # Use intervals between timed completions on *each* recording. A fast
    # recording cannot shorten the estimate for a slower one running beside it.
    return pg.execute(
        """WITH banks AS (
            SELECT j.ordinal,j.cost,count(*) total,
                count(*) FILTER(WHERE p.state='done') done,
                count(*) FILTER(WHERE p.state IN ('parent','running')) opened,
                max(p.advanced_at) last_progress,
                (max(p.advanced_at) FILTER(WHERE p.state='done') -
                 min(p.advanced_at) FILTER(WHERE p.state='done')) /
                 nullif(count(p.advanced_at) FILTER(WHERE p.state='done')-1,0) pace
            FROM radio.harvest_job j JOIN radio.harvest_pass p USING(plan,ordinal)
            WHERE j.plan=%s AND j.state='running' AND j.attempt=p.parent
            GROUP BY j.ordinal,j.cost
        ) SELECT sum(done+1),sum(opened),sum(total-done),
            extract(epoch FROM max(last_progress)),
            extract(epoch FROM max(last_progress+pace*(total-done))),
            count(*) FILTER(WHERE pace>interval '0' AND total>done),
            sum(cost*(done+1.)/(total+2.)) FROM banks""",
        (plan,),
    ).fetchone()


def snapshot(pg, plan, passes, *, supervising=False):
    """Return one consistent plan summary and counts attributable to each node."""
    with pg.transaction():
        pg.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        if supervising:
            # Even on the shortest lease leave time for renewal and supervision.
            pg.execute("SET LOCAL statement_timeout='500ms'")
        controls = dict(
            pg.execute("SELECT node,mode FROM radio.harvest_control WHERE plan=%s", (plan,))
        )
        paused = controls.pop("") in ("pause", "stop")
        opened = Counter(dict.fromkeys(controls, 0))
        completed = Counter()
        cost = progress = 0.0
        waiting = running = done = 0
        for node, finished, active, pending, remaining, accepted in pg.execute(
            """SELECT node,count(*) FILTER(WHERE state='done'),
                count(*) FILTER(WHERE state='running'),count(*) FILTER(WHERE state<>'done'),
                sum(cost) FILTER(WHERE state<>'done'),extract(epoch FROM max(accepted))
                FROM radio.harvest_job WHERE plan=%s GROUP BY node""",
            (plan,),
        ):
            if node:
                opened[node] += active
                completed[node] += finished
            done += finished
            running += active
            waiting += pending
            cost += float(remaining or 0)
            progress = max(progress, float(accepted or 0))
        passed = working = left = 0
        finish = 0.0
        if passes and running:
            passed, working, left, last, eta, known, credit = _passes(pg, plan)
            progress = max(progress, float(last or 0))
            cost -= float(credit or 0)
            if not paused and known == waiting:
                finish = float(eta)
            for node, count in pg.execute(
                """SELECT p.node,count(*) FROM radio.harvest_pass p
                JOIN radio.harvest_job j USING(plan,ordinal) WHERE p.plan=%s
                AND p.parent=j.attempt AND j.state='running' AND p.state='running'
                GROUP BY p.node""",
                (plan,),
            ):
                opened[node] += count
    values = {
        "files.done": done,
        "files.open": running,
        "files.waiting": waiting,
        "seconds.waiting": max(0.0, cost),
        "paused": int(paused),
        "finish": finish,
        "passes.done": int(passed or 0),
        "passes.open": int(working or 0),
        "passes.left": int(left or 0),
        "progress": progress,
    }
    return values, {
        node: {"node.open": count, "node.done": completed[node]} for node, count in opened.items()
    }


def observe(pg, fallback):
    """Walk seeded plans once. Unclaimed plans use the observer's public alias."""
    passes = supports_passes(pg)
    failed = False
    for (plan,) in pg.execute("SELECT plan FROM radio.harvest_plan"):
        stamp = time.time_ns()
        values, nodes = snapshot(pg, plan, passes)
        for node, local in (nodes or {fallback: {"node.open": 0, "node.done": 0}}).items():
            if not job_snapshots.observe(node, plan, values | local, stamp):
                failed = True
    if failed:
        raise leases.PlanError("could not export all queue readings")
