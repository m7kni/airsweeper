"""Finalise a deferred harvest against a disposable replica with invented recordings."""

import json

import numpy as np
import pytest

from airsweeper import cli
from airsweeper.harvest import cluster, discovery, leases, planner, replica
from airsweeper.synth.scene import mix, write_scene

pytest_plugins = ["tests.test_listen_search"]


@pytest.mark.parametrize("remaining", ["all_omitted", "missing", "unscanned"])
def test_deferred_discovery_finalise(postgres, tmp_path, capsys, remaining):
    pg, dsn = postgres
    centre, rate = 200_000_000, 192_000
    rng = np.random.default_rng(5)
    for name in ("first", "second"):
        write_scene(tmp_path, name, mix([], centre, rate, 1, rng), centre, rate)
    manifest = tmp_path / "plan.jsonl"
    # Observe is manual-only, and there are no manual channels in this plan.
    assert (
        cli.main(
            [
                "cluster-plan",
                str(tmp_path),
                "--defer-scan",
                "--reader",
                "observe",
                "--output",
                str(manifest),
            ]
        )
        == 0
    )
    cfg = {
        "node": "worker",
        "release": "invented",
        "plan": str(manifest),
        "dsn_file": str(dsn),
        "spool": str(tmp_path / "spool"),
        "results": str(tmp_path / "results"),
        "workers": 1,
        "threads": 1,
        "budget_mib": 1024,
        "copy_slots": 1,
        "lease_seconds": 60,
        "floor_bytes": 0,
        "result_floor_bytes": 0,
    }
    settings = tmp_path / "worker.json"
    settings.write_text(json.dumps(cfg))
    cluster.command([str(settings), "seed"])
    cluster.command([str(settings), "resume", "--all"])
    key, entries = leases.read_plan(manifest, cfg["release"], discovery=True)
    for _ in range(2 if remaining == "all_omitted" else 1):
        lease = leases.claim(pg, key, cfg, [], discovery=True)
        assert lease is not None
        selection = planner.discover(entries[lease.ordinal - 1])
        assert selection == {}
        assert discovery.complete(pg, key, cfg, lease, selection)

    if remaining == "missing":
        # An absent job without a completed scan is not a recorded omission.
        pg.execute("DELETE FROM radio.harvest_job WHERE plan=%s", (key,))
    jobs = pg.execute("SELECT state FROM radio.harvest_job WHERE plan=%s", (key,)).fetchall()
    assert jobs == ([("ready",)] if remaining == "unscanned" else [])
    capsys.readouterr()
    if remaining == "all_omitted":
        cluster.command([str(settings), "finalise"])
        assert "calls 0 messages 0 signals 0" in capsys.readouterr().out.splitlines()
    else:
        # The CLI's totals comparison can refuse unfinished work before refresh runs.
        # Exercise the final refresh gate itself, including the missing-job case.
        with pytest.raises(leases.PlanError, match=r"^finish loading this plan first$"):
            replica.refresh(pg, key, final=True)
