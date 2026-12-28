"""Run inside the example worker, with the closed single-machine store mounted at /single."""

from pathlib import Path

from airsweeper.harvest import bundles, cluster, leases


def compare() -> None:
    """Check the accepted attempts, including the job interrupted on worker one."""
    cfg = cluster.settings(Path("/config/node.json"))
    plan, entries = leases.read_plan(Path(cfg["plan"]), cfg["release"])
    with cluster.connect(cfg) as pg, pg.transaction():
        pg.execute("SET TRANSACTION READ ONLY")
        winners = pg.execute(
            """SELECT ordinal, node, artifact, digest FROM radio.harvest_job
               WHERE plan=%s AND state='done' AND loaded IS NOT NULL ORDER BY ordinal""",
            (plan,),
        ).fetchall()
    if len(winners) != len(entries) or winners[0][:3] != (1, "two", 2):
        raise RuntimeError("worker two did not finish the interrupted job on its next attempt")
    single = Path("/single/harvest.db")
    prior = bundles.carry_over(single, entries)
    for entry, (ordinal, node, artifact, digest) in zip(entries, winners, strict=True):
        target = Path(cfg["results"]) / plan / str(ordinal) / str(artifact)
        bundles.verify(target, digest)
        expected = bundles.audit_hash(
            single.parent,
            snapshot=single,
            recording=prior[ordinal][1],
            source=Path(entry["metadata"]),
        )
        if bundles.audit_hash(target) != expected:
            raise RuntimeError(f"recording {ordinal} differs from the single-machine harvest")
        with bundles.immutable(target / "harvest.db") as db:
            if not db.execute(
                "SELECT 1 FROM messages WHERE decoder='packet-pocsag' AND passed"
            ).fetchone():
                raise RuntimeError(f"recording {ordinal} has no checked pager messages")
        print(f"Recording {ordinal} matched on {node}, attempt {artifact}.")


if __name__ == "__main__":
    compare()
