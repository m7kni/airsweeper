"""Install a paused queue and publish whole recording generations, never individual events."""

import hashlib
import json
from contextlib import contextmanager
from pathlib import Path

from airsweeper.sigmf import RecordingError

from . import bundles, leases, move_schema, replica, store, winners


def _owner(previous, ordinal):
    return hashlib.sha256(f"recording:{previous}:{ordinal}".encode()).hexdigest()


def lock(pg):
    """Take the operator lock before taking a snapshot, without waiting for a rival."""
    # listen_embed.py holds 119323302 for embedding reservations.
    if not pg.execute("SELECT pg_try_advisory_lock(119323304)").fetchone()[0]:
        raise leases.PlanError("another release move is active")


@contextmanager
def locked(pg):
    """Cover every transaction, but do not depend on the server noticing a disconnect."""
    lock(pg)
    try:
        yield
    finally:
        if not pg.closed:
            pg.execute("SELECT pg_advisory_unlock(119323304)")


def history(pg, plan, *, moving=None):
    """Require the entire live chain to end here, apart from the move being switched."""
    if not pg.execute("SELECT to_regclass('radio.harvest_move')").fetchone()[0]:
        return [plan]
    parents = {
        target: (previous, phase)
        for target, previous, phase in pg.execute(
            "SELECT plan,previous,phase FROM radio.harvest_move WHERE phase<>'reverted' OR plan=%s",
            (plan,),
        )
        if target != moving
    }
    chain = [plan]
    while chain[-1] in parents:
        previous, phase = parents.pop(chain[-1])
        if phase != "accepted" or previous in chain:
            raise leases.PlanError("expected the latest accepted plan")
        chain.append(previous)
    if parents:
        raise leases.PlanError("another release move is active or has superseded this plan")
    return chain[::-1]


def guard(pg, plan, action):
    """Ordinary loaders cannot interpret a multi-source recording."""
    if not pg.execute("SELECT to_regclass('radio.harvest_move')").fetchone()[0]:
        return
    row = pg.execute(
        """SELECT plan,phase FROM radio.harvest_move
        WHERE plan=%s OR (previous=%s AND phase<>'reverted')""",
        (plan, plan),
    ).fetchone()
    if not row or action in {
        "status",
        "pause",
        "stop",
        "drain",
        "hold-load",
        "allow-load",
        "release",
    }:
        return
    if row == (plan, "staged") and action in {"retry", "run", "resume"}:
        return
    if action in {"conversations", "indexes"}:
        return
    raise leases.PlanError("use the release move command for this queue")


def work_entries(pg, plan, entries):
    guard(pg, plan, "run")
    if not pg.execute("SELECT to_regclass('radio.harvest_selection')").fetchone()[0]:
        return entries
    selected = list(entries)
    for ordinal, decision in pg.execute(
        "SELECT ordinal,decision FROM radio.harvest_selection WHERE plan=%s", (plan,)
    ):
        entry = entries[ordinal - 1]
        readers = decision["readers"]
        channels = [
            c
            for c in entry["channels"]
            if readers.get(c.split(":")[2], {}).get("action") == "rerun"
        ]
        selected[ordinal - 1] = {**entry, "channels": channels}
    return selected


def stage(pg, cfg, entries, report, evidence, expand, base):
    plan, previous = report["plan"], report["previous"]
    if not expand and any(r["dependencies"] for r in report["recordings"]):
        raise leases.PlanError("overlapping readers require --expand")
    original = history(pg, previous)[0]
    if leases.mode_of(pg, previous, "") == "resume":
        raise leases.PlanError("drain the previous queue first")
    rows = pg.execute(
        """SELECT ordinal,state,digest,artifact,legacy_id,loaded IS NOT NULL FROM radio.harvest_job
        WHERE plan=%s ORDER BY ordinal FOR UPDATE""",
        (previous,),
    ).fetchall()
    published = {}
    if pg.execute("SELECT to_regclass('radio.harvest_source')").fetchone()[0]:
        published = dict(pg.execute("SELECT source,digest FROM radio.harvest_source"))
    completed = {}
    selections = []
    prior_jobs = {i: values for i, *values in rows}
    left_out = []
    for decision in report["recordings"]:
        i = decision["ordinal"]
        state, digest, artifact, legacy, loaded = prior_jobs.get(
            i, ("left out", None, None, None, False)
        )
        if state != decision["prior"]:
            raise leases.PlanError(f"source changed at ordinal {i}")
        if state in {"running", "kept"}:
            raise leases.PlanError("finish open leases and reservations first")
        # An accepted job can have no attempt of its own, or only a subset
        # of the readers. Freeze the same complete sources the browser sees.
        prior = (digest, artifact, legacy)
        frozen = decision
        expected = digest if loaded else None
        if i in base:
            if state != "done" or not loaded:
                raise leases.PlanError(f"incomplete accepted job at ordinal {i}")
            frozen = {**decision, "base": base[i], "prior_job": prior}
            expected = winners.fingerprint(base[i]["layers"])
            prior = (None, None, None)  # the single-source columns are for the original queue
        # Reject clears the queue's loaded mark, not the last visible replica source.
        if published.get(_owner(original, i)) != expected:
            if base:
                raise leases.PlanError(f"accepted recording differs from replica at ordinal {i}")
            raise leases.PlanError(
                f"finish and load the previous queue replacement at ordinal {i}, then drain and stage again"
            )
        if decision.get("left_out"):
            left_out.append(i)
            continue
        if not any(d["action"] == "rerun" for d in decision["readers"].values()):
            if digest is None:
                raise leases.PlanError(f"unfinished recording unavailable at ordinal {i}")
            completed[i] = digest, legacy
        selections.append((plan, i, *prior, loaded, json.dumps(frozen)))
    pg.execute(move_schema.SCHEMA, prepare=False)
    leases.seed(
        pg, plan, entries, completed, nodes=cfg.get("nodes", {cfg["node"]: cfg}), omit=set(left_out)
    )
    if left_out:
        # Keep the two release inventories in their original positions. A later
        # move must distinguish a deliberate gap from a damaged source queue.
        reason = report["recordings"][left_out[0] - 1]["left_out"]
        evidence = [*evidence, {"left_out": left_out, "reason": reason}]
    pg.execute(
        "INSERT INTO radio.harvest_move(plan,previous,evidence) VALUES(%s,%s,%s)",
        (plan, previous, json.dumps(evidence)),
    )
    with pg.cursor() as cur:
        cur.executemany(
            "INSERT INTO radio.harvest_selection(plan,ordinal,prior_digest,prior_artifact,prior_legacy,prior_loaded,decision) VALUES(%s,%s,%s,%s,%s,%s,%s)",
            selections,
        )


def source_layer(plan, artifact, legacy, digest, readers):
    """Describe one immutable recording source in publication order."""
    return {
        "plan": plan,
        "artifact": artifact,
        "legacy": legacy,
        "digest": digest,
        "readers": sorted(readers),
    }


def _prior(previous, digest, artifact, rid, decision):
    if "base" in decision:
        return decision["base"]["layers"]
    if not digest:
        return []
    return [source_layer(previous, artifact, rid, digest, decision["readers"])]


def select(layers, readers):
    """Keep only covered readers, in the same source order for preview and publication."""
    changed = {name for name, info in readers.items() if info["action"] == "rerun"}
    inherited = readers.keys() - changed
    kept = [
        {**layer, "readers": sorted(names)}
        for layer in layers
        if (names := inherited.intersection(layer["readers"]))
    ]
    return kept, changed


def _publish(pg, cfg, plan, previous, original, i, legacy, revert, snapshots):
    with pg.transaction():
        pg.execute("SELECT pg_advisory_xact_lock(119323301)")
        row = pg.execute(
            f"""SELECT s.prior_digest,s.prior_artifact,s.prior_legacy,s.prior_loaded,s.decision,
                j.state,j.artifact,j.digest,j.loaded IS NOT NULL,({replica.TRUST}),
                p.ordinal,p.digest,p.artifact,p.legacy_id
            FROM radio.harvest_selection s JOIN radio.harvest_job j USING(plan,ordinal)
            LEFT JOIN LATERAL (SELECT ordinal,digest,artifact,legacy_id FROM radio.harvest_job
                WHERE plan=%s AND ordinal=s.ordinal FOR UPDATE) p ON true
            WHERE s.plan=%s AND s.ordinal=%s FOR UPDATE OF j""",
            (previous, plan, i),
        ).fetchone()
        (
            digest,
            artifact,
            rid,
            was_loaded,
            decision,
            state,
            attempt,
            fresh,
            loaded,
            trusted,
            previous_ordinal,
            *prior,
        ) = row
        if (previous_ordinal is None) != (decision["prior"] == "left out") or prior != decision.get(
            "prior_job", [digest, artifact, rid]
        ):
            raise leases.PlanError(f"source changed at ordinal {i}")
        if loaded != revert:
            return False
        if not revert and (state != "done" or not trusted):
            raise leases.PlanError(f"incomplete or held result at ordinal {i}")
        base = _prior(previous, digest, artifact, rid, decision)
        for layer in base:
            if not pg.execute(
                f"""SELECT 1 FROM radio.harvest_job j WHERE plan=%s AND ordinal=%s
                    AND digest=%s AND artifact IS NOT DISTINCT FROM %s
                    AND legacy_id IS NOT DISTINCT FROM %s AND {replica.TRUST} FOR SHARE""",
                (layer["plan"], i, layer["digest"], layer["artifact"], layer["legacy"]),
            ).fetchone():
                raise leases.PlanError(f"source held or changed at ordinal {i}")
        kept, rerun = select(base, decision["readers"])
        layers = base if revert else kept
        changed = set(decision["readers"]) if not was_loaded else rerun
        if rerun and not revert:
            layers.append(source_layer(plan, attempt, None, fresh, rerun))
        owner = _owner(original, i)
        # A kept recording already in the replica needs only its winner index.
        unchanged = was_loaded and decision.get("keep_others")
        if not revert or unchanged:
            source = pg.execute(
                "SELECT digest FROM harvest_source WHERE source=%s", (owner,)
            ).fetchone()
            if source != ((winners.fingerprint(base),) if was_loaded else None):
                raise leases.PlanError(f"unexpected replica source at ordinal {i}")
        if revert and not was_loaded:
            pg.execute(
                "DELETE FROM recording WHERE id=(SELECT recording_id FROM harvest_source WHERE source=%s)",
                (owner,),
            )
            pg.execute("DELETE FROM import_run WHERE source=%s", (owner,))
        elif not unchanged:
            from airsweeper.listen_replace import replace_sources

            spool = Path(cfg["spool"])
            spool.mkdir(mode=0o700, parents=True, exist_ok=True)
            with winners.sources(
                Path(cfg["results"]),
                i,
                layers,
                legacy,
                spool=spool,
                floor=cfg["floor_bytes"],
                snapshots=snapshots,
            ) as inputs:
                for path, *_ in inputs:
                    replica._check_layout(path)
                if rerun and not revert:
                    with bundles.immutable(inputs[-1][0]) as db:
                        [(stamp,)] = db.execute("SELECT stamp FROM indexed_input")
                        if decision["input_digest"] != hashlib.sha256(stamp.encode()).hexdigest():
                            raise leases.PlanError(f"input changed at ordinal {i}")
                        expected = {tuple(r) for r in decision["requests"] if r[2] in rerun}
                        actual = set(
                            db.execute("SELECT hz,width,decoder FROM work WHERE state='done'")
                        )
                        if expected != actual:
                            raise leases.PlanError(f"incomplete reader set at ordinal {i}")
                replace_sources(
                    pg,
                    owner,
                    winners.fingerprint(layers),
                    inputs,
                    changed,
                    # The frozen store is one database and has no files beside it.
                    sidecars=replica.sidecars(
                        (source[3], layer["digest"])
                        for source, layer in zip(inputs, layers, strict=True)
                        if layer["legacy"] is None
                    ),
                )
        pg.execute("DELETE FROM radio.harvest_winner WHERE plan=%s AND ordinal=%s", (plan, i))
        with pg.cursor() as cur:
            cur.executemany(
                "INSERT INTO radio.harvest_winner(plan,ordinal,reader,source_plan,artifact,legacy_id,digest) VALUES(%s,%s,%s,%s,%s,%s,%s)",
                [
                    (
                        plan,
                        i,
                        name,
                        layer["plan"],
                        layer["artifact"],
                        layer["legacy"],
                        layer["digest"],
                    )
                    for layer in layers
                    for name in layer["readers"]
                ],
            )
        pg.execute(
            "UPDATE radio.harvest_job SET loaded=CASE WHEN %s THEN NULL ELSE clock_timestamp() END WHERE plan=%s AND ordinal=%s",
            (revert, plan, i),
        )
        return not was_loaded or attempt is not None


def _lost(pg, plan, ordinal, entry):
    """An input can disappear between the inventory check and a worker opening it."""
    path = Path(entry["metadata"])
    try:
        meta = store.read_meta(path, sequential=True)
        if (path.parent / meta.file).exists():
            return False
    except RecordingError:
        reason = "unusable original after staging"
    else:
        reason = "missing original after staging"
    digest, legacy, decision = pg.execute(
        """SELECT prior_digest,prior_legacy,decision FROM radio.harvest_selection
        WHERE plan=%s AND ordinal=%s""",
        (plan, ordinal),
    ).fetchone()
    if "prior_job" in decision:
        digest, _, legacy = decision["prior_job"]
    if not digest:
        return False
    for item in decision["readers"].values():
        item.update(action="unavailable", reason=reason)
    pg.execute(
        "UPDATE radio.harvest_selection SET decision=%s WHERE plan=%s AND ordinal=%s",
        (json.dumps(decision), plan, ordinal),
    )
    pg.execute(
        """UPDATE radio.harvest_job SET state='done',digest=%s,legacy_id=%s,node=NULL,error=NULL
        WHERE plan=%s AND ordinal=%s""",
        (digest, legacy, plan, ordinal),
    )
    return True


def switch(pg, cfg, plan, entries, legacy, *, revert):
    """Serialise operators on their dedicated connection. Resume at the first uncommitted recording."""
    with locked(pg):
        _switch(pg, cfg, plan, entries, legacy, revert=revert)


def _switch(pg, cfg, plan, entries, legacy, *, revert):
    replica.initialise(pg)
    with pg.transaction():
        row = pg.execute(
            "SELECT previous,phase FROM radio.harvest_move WHERE plan=%s FOR UPDATE", (plan,)
        ).fetchone()
        if not row:
            raise leases.PlanError("unknown move")
        previous, phase = row
        if phase == "reverted" or (phase == "accepted" and not revert):
            return
        original = history(pg, previous, moving=plan)[0]
        if phase == "reverting" and not revert:
            raise leases.PlanError("finish reverting first")
        leases.control(pg, plan, "", "drain")
        jobs = pg.execute(
            "SELECT ordinal,state FROM radio.harvest_job WHERE plan=%s ORDER BY ordinal", (plan,)
        ).fetchall()
        if any(
            state == "running"
            or (not revert and state != "done" and not _lost(pg, plan, i, entries[i - 1]))
            for i, state in jobs
        ):
            raise leases.PlanError("finish the new queue first")
        pg.execute(
            "UPDATE radio.harvest_move SET phase=%s WHERE plan=%s",
            ("reverting" if revert else "accepting", plan),
        )
    snapshots = {}
    target = previous if revert else plan
    for ordinal, _ in jobs:
        with pg.transaction():
            changed = _publish(
                pg, cfg, plan, previous, original, ordinal, legacy, revert, snapshots
            )
            # Publish membership with the recording, even when a later result fails.
            if ordinal == jobs[-1][0]:
                final = (
                    not revert
                    or pg.execute(
                        "SELECT bool_and(loaded IS NOT NULL) FROM radio.harvest_job WHERE plan=%s",
                        (target,),
                    ).fetchone()[0]
                )
                replica.refresh(pg, target, final=final, rollup=True)
                pg.execute(
                    "UPDATE radio.harvest_move SET phase=%s WHERE plan=%s",
                    ("reverted" if revert else "accepted", plan),
                )
            elif changed:
                replica.refresh(pg, target, rollup=True)


def recordings(pg, chain, *, reverted=False):
    """Read the ordered sources for both planning and browser publication."""
    previous, plan = chain[-2:]
    jobs = []
    for i, legacy, digest, artifact, decision in pg.execute(
        "SELECT ordinal,prior_legacy,prior_digest,prior_artifact,decision FROM radio.harvest_selection WHERE plan=%s ORDER BY ordinal",
        (plan,),
    ).fetchall():
        if "base" in decision:
            legacy = decision["base"]["legacy"]
        if reverted:
            layers = _prior(previous, digest, artifact, legacy, decision)
            if not layers:
                continue
        else:
            layers = [
                source_layer(*values)
                for values in pg.execute(
                    """SELECT source_plan,artifact,legacy_id,digest,array_agg(reader) FROM radio.harvest_winner
                WHERE plan=%s AND ordinal=%s GROUP BY source_plan,artifact,legacy_id,digest
                ORDER BY array_position(%s::text[],source_plan)""",
                    (plan, i, chain),
                )
            ]
            if {name for layer in layers for name in layer["readers"]} != decision[
                "readers"
            ].keys():
                raise leases.PlanError("incomplete recording index")
        jobs.append({"ordinal": i, "legacy": legacy, "layers": layers})
    return jobs


def index(pg, plan):
    """Export a complete, ordered set. Never infer missing reader ownership from events."""
    row = pg.execute(
        "SELECT previous,phase FROM radio.harvest_move WHERE plan=%s", (plan,)
    ).fetchone()
    if not row or row[1] not in {"accepted", "reverted"}:
        raise leases.PlanError("finish accepting or reverting before export")
    previous, phase = row
    chain = [*history(pg, previous, moving=plan), plan]
    jobs = recordings(pg, chain, reverted=phase == "reverted")
    return {"plan": plan, "phase": phase, "recordings": jobs}
