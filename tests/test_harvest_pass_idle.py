"""Run the recording owner and its remote pass helper against a disposable queue."""

import time
from contextlib import ExitStack, contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
import pytest

from airsweeper.harvest import cluster, decode, leases, pass_queue, progress, stream
from airsweeper.synth.scene import mix, write_scene

pytest_plugins = ["tests.test_listen_search"]


def wait_for(ready):
    deadline = time.monotonic() + 20
    while not ready():
        assert time.monotonic() < deadline, "recording worker did not reach the fixture gate"
        time.sleep(0.01)


@contextmanager
def gated_input(_entry, cfg):
    """Use a small bank budget and hold the helper after real decoded windows."""
    gate = Path(cfg["spool"]) / "gate"
    completed = decode.completed
    windows = 0

    def finish_window(*, window=True):
        nonlocal windows
        completed(window=window)
        if window:
            windows += 1
            (gate / f"window-{windows}").touch()
            wait_for(lambda: (gate / f"continue-{windows}").exists())

    with ExitStack() as stack:
        stack.enter_context(patch.object(stream, "PASS_RATE", 125_000))
        if gate.exists():
            stack.enter_context(patch.object(decode, "completed", finish_window))
        yield


@pytest.mark.parametrize("scenario", ["advancing", "stuck", "expired", "replaced", "wall"])
def test_owner_idle_while_waiting_for_helper(postgres, tmp_path, monkeypatch, scenario):
    pg, _ = postgres
    tmp_path = tmp_path.resolve()  # The production spool refuses symlink components.
    monkeypatch.setenv("PYTHONPATH", str(Path(__file__).resolve().parents[1]))
    monkeypatch.setenv("OTEL_SDK_DISABLED", "true")
    centre, rate = 200_000_000, 160_000
    write_scene(
        tmp_path, "input", mix([], centre, rate, 10, np.random.default_rng(7)), centre, rate
    )
    entries = [
        {
            "metadata": str(tmp_path / "input.sigmf-meta"),
            "channels": [f"{centre + offset}:36000:observe" for offset in (-10000, 0, 10000)],
            "memory_mib": 128,
        }
    ]
    plan = "test"
    leases.seed(pg, plan, entries, {})
    leases.control(pg, plan, "", "resume")
    clock = tmp_path / "clock.json"
    origin = now = time.monotonic()
    progress.write(clock, {"frozen": now})
    monkeypatch.setattr(cluster, "time", SimpleNamespace(monotonic=lambda: now, time=time.time))
    results = tmp_path / "results"
    results.mkdir()
    shared = {
        "release": "test",
        "results": str(results),
        "workers": 1,
        "threads": 1,
        "budget_mib": 128,
        "copy_slots": 1,
        "floor_bytes": 0,
        "result_floor_bytes": 0,
        "lease_seconds": 120,
        "input": f"{__name__}:gated_input",
        "env": {"AIRSWEEPER_RUN_CLOCK": str(clock)},
        "_passes": True,
    }

    def advance(seconds):
        nonlocal now
        now = origin + seconds
        progress.write(clock, {"frozen": now})

    with ExitStack() as stack:

        def supervisor(name, idle, wall):
            spool = tmp_path / name / plan
            cfg = shared | {
                "node": name,
                "spool": str(spool.parent),
                "idle_seconds": idle,
                "timeout_seconds": wall,
            }
            spool.mkdir(parents=True)
            lock = stack.enter_context((spool / "node.lock").open("a"))
            active = {}

            @stack.callback
            def reap_workers():
                for child in active.values():
                    cluster.reap(child)

            def step():
                cluster.supervise(pg, cfg, plan, entries, spool, active, lock, False, False)

            return cfg, active, step

        _, owners, owner_step = supervisor("owner", 10, 11 if scenario == "wall" else 40)
        helper_cfg, helpers, helper_step = supervisor("helper", 30, 40)
        gate = tmp_path / "helper" / "gate"
        gate.mkdir()
        owner_step()
        [(lease, owner)] = owners.items()
        origin = owner.began
        advance(0)
        request = owner.root / "request.json"
        wait_for(lambda: progress.read(request).get("part") == 2)
        assert progress.read(request)["total"] == 3
        owner_step()  # Plan the remaining bank before the second node can claim it.
        helper_step()
        [(reservation, helper)] = helpers.items()
        assert (reservation.ordinal, reservation.attempt, reservation.part) == (
            lease.ordinal,
            lease.attempt,
            3,
        )
        wait_for(lambda: progress.read(request).get("part") == 3)
        wait_for((gate / "window-1").exists)
        helper_step()
        owner_step()
        assert not (owner.root / "receipt.json").exists()
        assert progress.read(owner.root / "answer.json")["part"] == 2

        advance(6)
        if scenario in {"advancing", "wall"}:
            (gate / "continue-1").touch()
            wait_for((gate / "window-2").exists)
        helper_step()
        owner_step()
        assert owner.proc.poll() is None

        advance(12)
        if scenario != "stuck":
            prior = 2 if scenario in {"advancing", "wall"} else 1
            (gate / f"continue-{prior}").touch()
            wait_for((gate / f"window-{prior + 1}").exists)
        helper_step()
        assert helper.proc.poll() is None
        [worker] = cluster.local_progress(helper_cfg, plan)["workers"]
        assert worker["windows"] == {"stuck": 1, "expired": 2, "replaced": 2}.get(scenario, 3)
        if scenario in {"expired", "replaced"}:
            # Change only the helper's SQL fence; its recent window is still visible.
            pg.execute(
                "UPDATE radio.harvest_pass SET expires=clock_timestamp() "
                "WHERE plan=%s AND ordinal=%s AND part=%s",
                (plan, lease.ordinal, reservation.part),
            )
            if scenario == "replaced":
                replacement = pass_queue.claim(pg, plan, helper_cfg, [], False)
                assert replacement is not None and replacement.generation > reservation.generation
        # Disable new claims without stopping either current lease.
        leases.control(pg, plan, "owner", "drain")
        owner_step()
        if scenario != "advancing":
            assert not owners and owner.proc.poll() is not None
            return

        assert lease in owners and owner.proc.poll() is None, (
            "owner was reaped despite advancing windows on its awaited pass"
        )
        assert progress.read(owner.root / "answer.json")["part"] == 2
        (gate / "continue-3").touch()
        assert helper.proc.wait(timeout=20) == 0
        leases.control(pg, plan, "helper", "drain")
        helper_step()
        owner_step()
        assert owner.proc.wait(timeout=20) == 0
        owner_step()
        assert leases.counts(pg, plan) == {"done": 1, "loaded": 0}
