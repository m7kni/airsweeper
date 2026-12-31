"""Exercise supervisor receipt settlement with sealed, invented pass archives."""

import os
from pathlib import Path
from types import SimpleNamespace
from zipfile import ZipFile

import pytest

from airsweeper.harvest import bundles, cluster, leases, pass_exchange, pass_queue, progress
from tests.test_harvest_pass_queue import node

pytest_plugins = ["tests.test_listen_search"]

PLAN = "p"
SETTINGS = "a" * 64
SOURCE = "b" * 64
EMPTY_BANK = SimpleNamespace(requests=())


def reserve_passes(pg, cfg, parent):
    root = cluster.setup(cfg, PLAN, {}, parent, 1, Path(cfg["spool"]) / PLAN)
    progress.write(
        root / "request.json",
        {"part": 2, "total": 4, "settings": SETTINGS, "source": SOURCE, "saved": [1]},
    )
    pass_queue.coordinate(pg, PLAN, cfg, parent, root)
    assert progress.read(root / "answer.json")["part"] == 2
    return root


@pytest.fixture
def running_passes(postgres, tmp_path):
    pg, _ = postgres
    tmp_path = tmp_path.resolve()  # The spool rejects symlink components.
    owner, helper = node(tmp_path, "owner"), node(tmp_path, "helper")
    leases.seed(pg, PLAN, [{"memory_mib": 128}], {})
    leases.control(pg, PLAN, "", "resume")
    parent = leases.claim(pg, PLAN, owner, [])
    assert parent is not None
    root = reserve_passes(pg, owner, parent)
    return pg, owner, helper, parent, root


def seal(cfg, lease, staging):
    root = cluster.setup(cfg, PLAN, {}, lease, 1, Path(cfg["spool"]) / PLAN)
    progress.write(staging / "settings.json", {"key": SETTINGS})
    pass_exchange.publish(root, staging, EMPTY_BANK, {}, 1.0, SimpleNamespace(traces={}), SOURCE)
    target = Path(progress.read(root / "attempt.json")["target"])
    archive = pass_exchange.location(target, lease.attempt, lease.part, lease.generation)
    digest = progress.read(root / "receipt.json")["digest"]
    assert bundles.sha(archive) == digest
    return root, archive, digest


def new_parent(pg, owner, parent):
    assert leases.finish(pg, PLAN, owner["node"], parent.ordinal, parent.attempt, stopped=True)
    newer = leases.claim(pg, PLAN, owner, [])
    assert newer is not None and newer.attempt > parent.attempt
    return newer, reserve_passes(pg, owner, newer)


def has_receipt(root, receipt, attempt):
    # An interrupted directory can keep the same evidence for a safe retry.
    return any(
        progress.read(path) == receipt and progress.read(path.with_name("attempt.json")) == attempt
        for path in root.parent.glob(f"{root.name}*/receipt.json")
    )


@pytest.mark.parametrize("fence", ["parent", "generation"])
def test_late_rejected_seal_keeps_cleanup_evidence(running_passes, tmp_path, fence):
    pg, owner, helper, parent, _ = running_passes
    late = pass_queue.claim(pg, PLAN, helper, [], False)
    assert late is not None and late.part == 4
    other = pass_queue.claim(pg, PLAN, helper, [late], False)
    assert other is not None and other.part == 3
    root, other_archive, other_digest = seal(helper, other, tmp_path)
    cluster._finish_helper(pg, PLAN, helper, other, root)

    if fence == "parent":
        parent, _ = new_parent(pg, owner, parent)
    else:
        pg.execute(
            "UPDATE radio.harvest_pass SET expires=clock_timestamp() "
            "WHERE plan=%s AND ordinal=%s AND part=%s",
            (PLAN, late.ordinal, late.part),
        )
    winner = pass_queue.claim(pg, PLAN, owner, [parent], True)
    assert winner is not None and winner.part == late.part and winner.generation > late.generation
    root, winning_archive, winning_digest = seal(owner, winner, tmp_path)
    cluster._finish_helper(pg, PLAN, owner, winner, root)

    root, rejected_archive, _ = seal(helper, late, tmp_path)
    receipt = progress.read(root / "receipt.json")
    attempt = progress.read(root / "attempt.json")
    unrelated = rejected_archive.with_name("unrelated.zip")
    unrelated.write_bytes(b"not a pass archive")
    cluster._finish_helper(pg, PLAN, helper, late, root)

    assert bundles.sha(winning_archive) == winning_digest
    assert bundles.sha(other_archive) == other_digest
    assert unrelated.read_bytes() == b"not a pass archive"
    assert pg.execute(
        "SELECT artifact,generation,digest FROM radio.harvest_pass "
        "WHERE plan=%s AND ordinal=%s AND part=%s",
        (PLAN, winner.ordinal, winner.part),
    ).fetchone() == (winner.attempt, winner.generation, winning_digest)
    gone = not rejected_archive.exists() and not rejected_archive.is_symlink()
    assert gone or has_receipt(root, receipt, attempt), (
        "rejected helper archive lost its cleanup receipt"
    )
    if not gone:
        assert (
            not rejected_archive.is_symlink() and bundles.sha(rejected_archive) == receipt["digest"]
        )


@pytest.mark.parametrize("reparent", [False, True], ids=["same-parent", "adopted-by-new-parent"])
def test_accepted_seal_survives_receipt_replay(running_passes, tmp_path, reparent):
    pg, owner, helper, parent, parent_root = running_passes
    reservation = pass_queue.claim(pg, PLAN, helper, [], False)
    assert reservation is not None and reservation.part == 4
    root, archive, digest = seal(helper, reservation, tmp_path)
    # The process stopped after SQL accepted the archive, before removing the local receipt.
    assert pass_queue.settle(pg, PLAN, helper, reservation, digest=digest)
    if reparent:
        parent, parent_root = new_parent(pg, owner, parent)

    cluster._finish_helper(pg, PLAN, helper, reservation, root)

    progress.write(parent_root / "request.json", {"part": 4})
    pass_queue.coordinate(pg, PLAN, owner, parent, parent_root)
    assert progress.read(parent_root / "answer.json") == {
        "part": 4,
        "artifact": reservation.attempt,
        "generation": reservation.generation,
        "digest": digest,
    }
    assert bundles.sha(archive) == digest
    assert pass_exchange.receive(parent_root, tmp_path, EMPTY_BANK, 4, 4, SOURCE, None, None) == (
        {},
        {},
        1.0,
        None,
        SOURCE,
    )


@pytest.mark.parametrize("uncertain", ["digest", "identity", "symlink", "hardlink"])
def test_rejected_seal_with_uncertain_provenance_is_left_alone(running_passes, tmp_path, uncertain):
    pg, owner, helper, parent, _ = running_passes
    late = pass_queue.claim(pg, PLAN, helper, [], False)
    assert late is not None and late.part == 4
    new_parent(pg, owner, parent)
    root, archive, _ = seal(helper, late, tmp_path)
    neighbour = archive.with_name("neighbour.zip")
    if uncertain == "digest":
        archive.write_bytes(b"different bytes")
    elif uncertain == "identity":
        with ZipFile(archive, "w") as foreign:
            foreign.writestr("identity", f'["{SETTINGS}","{SOURCE}",3,1.0]')
        progress.write(root / "receipt.json", {"digest": bundles.sha(archive)})
    elif uncertain == "symlink":
        archive.rename(neighbour)
        archive.symlink_to(neighbour.name)
    else:
        os.link(archive, neighbour)
    info = archive.lstat()
    content = archive.read_bytes()
    receipt = progress.read(root / "receipt.json")
    attempt = progress.read(root / "attempt.json")

    cluster._finish_helper(pg, PLAN, helper, late, root)

    assert os.path.samestat(archive.lstat(), info) and archive.read_bytes() == content
    if uncertain in {"symlink", "hardlink"}:
        assert neighbour.read_bytes() == content
    assert has_receipt(root, receipt, attempt), "unverified helper archive lost its cleanup receipt"
