"""Synthetic node spool, storage outage and lease handover. No radio or database."""

import fcntl
import hashlib
import io
import itertools
import os
import select
import signal
import subprocess
import time
from contextlib import nullcontext
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from PIL import Image

from airsweeper import cli
from airsweeper.harvest import bundles, cluster, leases, progress, recording


@pytest.fixture
def node(tmp_path):
    plan_file = tmp_path / "plan"
    entry = {
        "metadata": str(tmp_path / "scene.sigmf-meta"),
        "channels": ["200000000:15000:listen-am"],
        "memory_mib": 1,
    }
    progress.write(plan_file, entry)
    plan, _ = leases.read_plan(plan_file, "synthetic")
    cfg = {
        "node": "worker",
        "spool": str(tmp_path / "spool"),
        "results": str(tmp_path / "shared"),
        "dsn_file": str(tmp_path / "unused"),
        "plan": str(plan_file),
        "release": "synthetic",
        "result_floor_bytes": 0,
        "floor_bytes": 0,
        "workers": 2,
        "threads": 2,
        "copy_slots": 1,
        "budget_mib": 2,
        "lease_seconds": 10,
        "timeout_seconds": 60,
        "idle_seconds": 30,
    }
    progress.write(tmp_path / "settings", cfg)
    spool = Path(cfg["spool"]) / plan
    spool.mkdir(parents=True)
    (spool / "node.lock").touch()
    marks = spool / "marks/1"
    marks.mkdir(parents=True)
    (marks / "lock").touch()
    lease = leases.Lease(1, 1, 1, 1)
    root = cluster.setup(cfg, plan, entry, lease, 1, spool)
    folder = root / "result"
    folder.mkdir()
    (folder / "harvest.db").write_bytes(b"synthetic")
    return SimpleNamespace(
        cfg=cfg,
        plan=plan,
        spool=spool,
        root=root,
        marks=marks,
        lease=lease,
        folder=folder,
        target=Path(cfg["results"]) / plan / "1/1",
    )


def seal(node):
    manifest = node.folder / "manifest.json"
    progress.write(manifest, {"files": bundles.manifest(node.folder)})
    return bundles.sha(manifest)


def test_publication_outage(node, monkeypatch):
    digest = seal(node)
    delays = []

    def wait(delay):
        delays.append(delay)
        assert len(delays) <= 5, "unbounded publication retries"

    monkeypatch.setattr(recording, "time", SimpleNamespace(sleep=wait))
    with pytest.raises(OSError):
        recording.execute(node.root)
    assert len(delays) >= 2 and all(a < b for a, b in itertools.pairwise(delays))
    assert not (node.root / "receipt.json").exists()
    bundles.verify(node.folder, digest)
    node.target.parents[2].mkdir()
    recording.execute(node.root)
    assert progress.read(node.root / "receipt.json")["digest"] == digest
    bundles.verify(node.target, digest)


def test_two_publishers_share_the_ordinal_lock(node, monkeypatch):
    digest = seal(node)
    other = cluster.setup(node.cfg, node.plan, {}, leases.Lease(1, 2, 1, 1), 2, node.spool)
    (other / "result").mkdir()
    (other / "result/harvest.db").write_bytes(b"another attempt")
    progress.write(other / "result/manifest.json", {"files": bundles.manifest(other / "result")})

    def wake(_delay):
        node.target.parents[2].mkdir()
        with pytest.raises(BlockingIOError):
            recording.execute(other)

    monkeypatch.setattr(recording, "time", SimpleNamespace(sleep=wake))
    recording.execute(node.root)
    assert not (other / "receipt.json").exists()
    bundles.verify(node.target, digest)


def test_crash_after_atomic_publish(node, monkeypatch):
    digest = seal(node)
    node.target.parents[2].mkdir()
    rename = Path.rename

    def crash(path, target):
        result = rename(path, target)
        if target == node.target:
            raise SystemExit
        return result

    with monkeypatch.context() as patch:
        patch.setattr(Path, "rename", crash)
        with pytest.raises(SystemExit):
            recording.execute(node.root)
    assert not (node.root / "receipt.json").exists()
    inode = node.target.stat().st_ino
    recording.execute(node.root)
    assert node.target.stat().st_ino == inode
    assert progress.read(node.root / "receipt.json")["digest"] == digest
    bundles.verify(node.target, digest)


class Queue:
    """A completed second attempt, or a running first attempt already out of retries."""

    autocommit = True
    info = SimpleNamespace(transaction_status=0)
    done = True
    failed = False
    artifact = 2
    digest = None

    def transaction(self):
        return nullcontext()

    def execute(self, sql, params: tuple = ()):
        if sql.startswith("SELECT to_regclass"):
            return SimpleNamespace(fetchone=lambda: (None,))
        if sql.startswith("SELECT node,mode FROM"):
            return [("", "drain")]
        if sql.startswith("UPDATE radio.harvest_job j SET heartbeat"):
            return [(1, 1)]
        if sql.startswith("UPDATE radio.harvest_job SET crashes"):
            return SimpleNamespace(rowcount=0)
        if "state=CASE" in sql:
            assert params[7] is None, "a failed publisher cannot supply a digest"
            self.failed = bool(params[0] or params[1] == "error")
            return SimpleNamespace(rowcount=1)
        if sql.startswith("SELECT state,count"):
            return [("error" if self.failed else "running", 1)]
        if sql.startswith("SELECT ordinal FROM"):
            return [(1,)] if self.done else []
        if "FOR UPDATE" in sql:
            assert "state='done'" in sql and "expires IS NULL" in sql
            return SimpleNamespace(
                fetchone=lambda: (self.artifact, self.digest, "other") if self.done else None
            )
        raise AssertionError(sql)


@pytest.mark.parametrize("elapsed", ["idle", "wall"])
def test_sealed_timeout(node, monkeypatch, elapsed):
    digest = seal(node)
    pg = Queue()
    pg.done = False
    proc = Mock(returncode=-signal.SIGKILL)
    proc.poll.return_value = None
    monkeypatch.setattr(os, "killpg", Mock())
    child = cluster.Child(node.root, proc, 1, oom=10**12)
    if elapsed == "idle":
        child.last = time.monotonic() - 31
    else:
        child.began = time.monotonic() - 61
    active = {node.lease: child}
    cluster.supervise(pg, node.cfg, node.plan, [], node.spool, active, None, False, False)
    assert not active and pg.failed, "sealed worker escaped its deadline"
    bundles.verify(node.root.with_suffix(".interrupted") / "result", digest)


class Accepted(Queue):
    def execute(self, sql, params: tuple = ()):
        if "state=CASE" in sql:
            self.digest = params[7]
            self.artifact = params[8]
            return SimpleNamespace(rowcount=1)
        if "FOR UPDATE" in sql:
            assert "state='done'" in sql and "expires IS NULL" in sql
            return SimpleNamespace(fetchone=lambda: (self.artifact, self.digest, "worker"))
        return super().execute(sql, params)


@pytest.mark.parametrize(("shutdown", "retry"), [(False, False), (True, False), (False, True)])
def test_readback_never_blocks_sibling_renewal(node, monkeypatch, shutdown, retry):
    renewed = Event()
    blocked = []

    class Siblings(Accepted):
        mode = "drain"

        def execute(self, sql, params: tuple = ()):
            if sql.startswith("SELECT node,mode FROM"):
                return [("", self.mode)]
            if sql.startswith("UPDATE radio.harvest_job j SET heartbeat"):
                if params[1] == [2]:
                    renewed.set()
                return [(i, 1) for i in params[1]]
            return super().execute(sql, params)

    def stalled(*args):
        if not renewed.wait(timeout=1):
            blocked.append(True)
        raise OSError("unavailable")

    seal(node)
    node.target.parents[2].mkdir()
    recording.execute(node.root)
    other = leases.Lease(2, 1, 1, 1)
    active = {
        node.lease: cluster.Child(node.root, Mock(poll=lambda: 0), 1),
        other: cluster.Child(node.spool / "2-1", Mock(poll=lambda: None), 2),
    }
    if retry:
        del active[node.lease]
        audio = node.marks / "result/audio"
        audio.mkdir(parents=True)
        blob = b"P6\n1 1\n255\n" + bytes(3)
        checkpoint = audio / (hashlib.sha256(blob).hexdigest() + ".ppm")
        checkpoint.write_bytes(blob)
    pg = Siblings()
    monkeypatch.setattr(cluster, "_readback", stalled)
    # The real reader process reports reaching readback through a pipe and then
    # stalls. No mount or live PostgreSQL server is involved.
    read_fd, write_fd = os.pipe()
    launch = subprocess.Popen

    def reader(args, **kwargs):
        kwargs["pass_fds"] += (write_fd,)
        script = f"""
import os, signal, sys
from contextlib import nullcontext
sys.path.insert(0, os.getcwd())
from tests.test_harvest_publication import Accepted
from airsweeper.harvest import cluster
cluster.connect = lambda cfg: nullcontext(Accepted())
def stall(*args):
    os.write({write_fd}, b'R')
    signal.pause()
cluster._readback = stall
"""
        return launch([*args[:-1], script + args[-1]], **kwargs)

    monkeypatch.setattr(subprocess, "Popen", reader)
    with (node.spool / "node.lock").open("rb") as lock:
        readers = cluster.Readbacks(node.cfg, node.plan, lock)
        try:

            def tick():
                return cluster.supervise(
                    pg, node.cfg, node.plan, [], node.spool, active, lock, False, False, readers
                )

            assert tick() == (False, False)
            assert select.select([read_fd], [], [], 10)[0], "reader never reached readback"
            assert os.read(read_fd, 1) == b"R"
            renewed.clear()
            assert tick() == (False, False)
            assert renewed.is_set() and not blocked, (
                "publication readback blocked sibling heartbeat"
            )
            assert list(active) == [other]
            # The two slots are still occupied. Resume must not claim another
            # job, and drain must not finish when only verification remains.
            pg.mode = "resume"
            assert tick() == (False, False)
            pg.mode = "drain"
            active.clear()
            assert tick() == (False, False)
            [(proc, deadline)] = readers.jobs.values()
            assert proc.poll() is None
            if shutdown:
                readers.close()
            else:
                monkeypatch.setattr(
                    cluster, "time", SimpleNamespace(monotonic=lambda: deadline + 1)
                )
                readers.poll()
            assert proc.wait(timeout=5) == -signal.SIGKILL
            readers.poll()
            assert not readers
            if retry:
                assert checkpoint.read_bytes() == blob
            else:
                assert (
                    node.root.with_suffix(".accepted") / "result/harvest.db"
                ).read_bytes() == b"synthetic"
        finally:
            os.close(read_fd)
            os.close(write_fd)
            readers.close()


def test_accepted_scene(node, tmp_path, monkeypatch):
    from tests.test_harvest_cluster import example

    monkeypatch.setattr(os, "environ", os.environ.copy())
    row = example(tmp_path, 2)
    source = Path(row["metadata"])
    original = bundles.sha(source)
    lease = leases.Lease(2, 1, 512, 1)
    root = cluster.setup(node.cfg, node.plan, row, lease, 2, node.spool)
    node.target.parents[2].mkdir()
    recording.execute(root)
    digest = progress.read(root / "receipt.json")["digest"]
    pg = Accepted()
    # Recover the published receipt through the real subprocess boundary. Only
    # replace the database connection, with a separately constructed winner.
    launch = subprocess.Popen

    def reader(args, **kwargs):
        script = f"""
import os, sys
from contextlib import nullcontext
sys.path.insert(0, os.getcwd())
from tests.test_harvest_publication import Accepted
from airsweeper.harvest import cluster
pg = Accepted()
pg.artifact = 1
pg.digest = {digest!r}
cluster.connect = lambda cfg: nullcontext(pg)
"""
        return launch([*args[:-1], script + args[-1]], **kwargs)

    monkeypatch.setattr(subprocess, "Popen", reader)
    with (node.spool / "node.lock").open("rb") as lock:
        readers = cluster.Readbacks(node.cfg, node.plan, lock)
        try:
            # The fixture's unfinished sibling already owns the other slot.
            assert cluster.recovery(
                pg, node.plan, node.cfg, node.spool, lock, {node.lease: None}, readers
            )
            [(proc, _)] = readers.jobs.values()
            assert proc.wait(timeout=15) == 0
            readers.poll()
            assert not readers
        finally:
            readers.close()
    cluster.clean_marks(pg, node.plan, node.spool, [], node.cfg)
    bundles.verify(node.target.parents[1] / "2/1", digest)
    assert bundles.sha(source) == original
    assert not root.with_suffix(".accepted").exists()
    assert not (node.spool / "marks/2/result").exists()


def inline_reader(node, pg, monkeypatch):
    # Run the same verification entry point without a process per matrix case.
    monkeypatch.setattr(cluster, "connect", lambda cfg: nullcontext(pg))
    return SimpleNamespace(
        submit=lambda name: cluster._verify_accepted(
            node.cfg, node.plan, name, time.monotonic() + 10
        )
    )


def picture_png():
    with io.BytesIO() as out, Image.new("RGB", (1, 1), (19, 41, 97)) as image:
        image.save(out, "PNG")
        return out.getvalue()


@pytest.fixture(params=("ppm", "png"))
def picture_job(node, tmp_path, monkeypatch, request):
    from airsweeper import harvest, listen, listen_devices, listen_space
    from airsweeper.harvest import decode
    from tests.helpers import record

    monkeypatch.setattr(os, "environ", os.environ.copy())
    is_weather = request.param == "png"
    hz = 137100000 if is_weather else 144500000
    centre = hz if is_weather else hz - 31000
    meta, reader = record(tmp_path, [], seconds=1, centre_hz=centre, rate_hz=1000000)
    reader.close()
    blob = picture_png() if is_weather else b"P6\n1 1\n255\n" + bytes(3)
    digest = hashlib.sha256(blob).hexdigest()
    name = f"{digest}.{request.param}"

    def picture(cut, hz, iq, mode, *, work):
        (work / name).write_bytes(blob)
        return listen.Batch(
            observations=[
                {
                    "frequency_hz": hz,
                    "mode": mode,
                    "utc": cut.start.isoformat(),
                    "sample_offset": cut.first,
                    "decoded": {"file": name, "sha256": digest},
                    "passed": False,
                    "decoder": "listen_amateur",
                    "decoder_version": "1",
                    "check": None,
                }
            ]
        )

    def weather(iq, rate, mode, *, output, use_picture_environment):
        (output / name).write_bytes(blob)
        yield (
            0.0,
            "CCSDS Reed-Solomon (255,223)",
            {
                "type": mode,
                "image": name,
                "variant": "meteor_m2-x_lrpt",
                "width": 1,
                "height": 1,
                "frames_in_run": 3,
            },
        )

    if is_weather:
        monkeypatch.delenv("AIRSWEEPER_PASSES", raising=False)
        monkeypatch.setattr(listen_space, "read", weather)
        channel = f"{hz}:200000:packet-lrpt"
    else:
        monkeypatch.setitem(listen_devices.DEVICES, "sstv", ("amateur", 48000))
        monkeypatch.setattr(listen, "decode_channel", picture)
        for module in (harvest, decode):
            monkeypatch.setattr(module, "EXTRA", module.EXTRA | {"listen-sstv"})
        channel = f"{hz}:15000:listen-sstv:detector"
    entry = {
        "metadata": str((tmp_path / meta.file).with_suffix(".sigmf-meta")),
        "channels": [channel],
    }
    lease = leases.Lease(2, 1, 512, 1)
    root = cluster.setup(node.cfg, node.plan, entry, lease, 1, node.spool)
    node.target.parents[2].mkdir()
    recording.execute(root)
    journal = node.spool / "marks/2/result"
    target = node.target.parents[1] / "2/1"
    (staged,) = (journal / ".unfinished").rglob(name)
    assert staged.samefile(journal / "audio" / name) and staged.samefile(
        root / "result/audio" / name
    )
    return SimpleNamespace(
        root=root, lease=lease, journal=journal, target=target, name=name, staged=staged, blob=blob
    )


@pytest.mark.parametrize("retry", [False, True])
def test_verified_picture_checkpoint(node, picture_job, monkeypatch, retry):
    job = picture_job
    pg = Accepted()
    if retry:
        held = job.journal.rename(job.journal.with_name("held"))
    assert cluster.reconcile(
        pg, node.plan, node.cfg, job.root, job.lease, inline_reader(node, pg, monkeypatch)
    )
    if retry:
        held.rename(job.journal)
        cluster.clean_marks(pg, node.plan, node.spool, [], node.cfg)
    bundles.verify(job.target, pg.digest)
    assert (job.target / "audio" / job.name).read_bytes() == job.blob
    assert not job.root.with_suffix(".accepted").exists(), "verified picture attempt leaked"
    assert not job.journal.exists(), "verified picture journal leaked"


def test_retain_picture_with_wrong_digest_name(node, monkeypatch):
    audio = node.folder / "audio"
    audio.mkdir()
    name = "0" * 64 + ".png"
    png = picture_png()
    (audio / name).write_bytes(png)
    digest = seal(node)
    node.target.parents[2].mkdir()
    recording.execute(node.root)
    bundles.verify(node.target, digest)  # The manifest is valid, but the digest name is not.
    pg = Accepted()
    assert cluster.reconcile(
        pg, node.plan, node.cfg, node.root, node.lease, inline_reader(node, pg, monkeypatch)
    )
    assert (node.root.with_suffix(".accepted") / "result/audio" / name).read_bytes() == png
    assert (node.target / "audio" / name).read_bytes() == png


@pytest.mark.parametrize(
    "fault", ["copy", "unknown", "unowned", "symlink", "nested", "damaged", "winner", "excess"]
)
def test_uncertain_picture_journal_stays(node, picture_job, monkeypatch, fault):
    job = picture_job
    pg = Accepted()
    if fault == "copy":
        job.staged.unlink()
        job.staged.write_bytes(job.blob)
    elif fault == "unknown":
        suffix = ".other" if job.staged.suffix == ".png" else ".png"
        job.staged.with_suffix(suffix).write_bytes(job.blob)
    elif fault == "unowned":
        blob = b"unowned synthetic media"
        job.staged.with_name(hashlib.sha256(blob).hexdigest() + ".png").write_bytes(blob)
    elif fault == "symlink":
        job.staged.unlink()
        job.staged.symlink_to(job.target / "audio" / job.name)
    elif fault == "nested":
        job.staged.with_suffix(".ppm.extra").mkdir()
    elif fault == "damaged":
        (job.target / "audio" / job.name).write_bytes(b"bad")
    elif fault == "excess":
        monkeypatch.setattr(cluster, "_MAX_ENTRIES", 3)
    else:
        held = job.journal.rename(job.journal.with_name("held"))
    assert cluster.reconcile(
        pg, node.plan, node.cfg, job.root, job.lease, inline_reader(node, pg, monkeypatch)
    )
    if fault == "winner":
        held.rename(job.journal)
        pg.digest = "0" * 64
    if fault in ("damaged", "excess"):
        assert job.root.with_suffix(".accepted").is_dir()
    cluster.clean_marks(pg, node.plan, node.spool, [], node.cfg)
    assert job.staged.read_bytes() == job.blob
    assert (job.journal / "audio" / job.name).read_bytes() == job.blob
    assert next(job.journal.rglob("windows.db")).is_file()
    if fault == "symlink":
        assert job.staged.is_symlink()


def test_many_accepted_publications(node, monkeypatch):
    pg = Accepted()
    node.target.parents[2].mkdir()
    for i in range(1, 21):
        if i > 1:
            node.lease = leases.Lease(i, 1, 1, 1)
            node.root = cluster.setup(node.cfg, node.plan, {}, node.lease, 1, node.spool)
            node.folder = node.root / "result"
            node.folder.mkdir()
            (node.folder / "harvest.db").write_bytes(f"example {i}".encode())
        digest = seal(node)
        recording.execute(node.root)
        assert cluster.reconcile(
            pg, node.plan, node.cfg, node.root, node.lease, inline_reader(node, pg, monkeypatch)
        )
        bundles.verify(node.target.parents[1] / str(i) / "1", digest)
    assert not list(node.spool.rglob("harvest.db")), "verified publications leaked private copies"


@pytest.mark.parametrize(
    "fault",
    ["damage", "missing", "digest", "attempt", "busy", "alias", "transaction", "store-lock"],
)
def test_retain_unconfirmed_publication(node, fault, capsys, monkeypatch):
    class Uncertain(Accepted):
        def execute(self, sql, params: tuple = ()):
            result = super().execute(sql, params)
            if "state=CASE" in sql:
                if fault == "digest":
                    self.digest = "0" * 64
                elif fault == "attempt":
                    self.artifact = 2
            return result

    digest = seal(node)
    node.target.parents[2].mkdir()
    recording.execute(node.root)
    if fault == "damage":
        (node.target / "harvest.db").write_bytes(b"changed")
    elif fault == "missing":
        node.target.rename(node.target.with_name("lost"))
    elif fault == "alias":
        node.target.rename(node.target.with_name("other"))
        node.target.symlink_to(node.folder, target_is_directory=True)
    pg = Uncertain()
    if fault == "transaction":
        pg.info = SimpleNamespace(transaction_status=2)
    path = node.folder / "harvest.lock" if fault == "store-lock" else node.marks / "lock"
    with path.open("a") as lock:
        if fault in ("busy", "store-lock"):
            fcntl.flock(lock, fcntl.LOCK_EX)
        assert cluster.reconcile(
            pg, node.plan, node.cfg, node.root, node.lease, inline_reader(node, pg, monkeypatch)
        )
    [manifest] = node.spool.rglob("manifest.json")
    bundles.verify(manifest.parent, digest)
    log = capsys.readouterr().err
    assert "ordinal=1" in log and "bytes=" in log and str(node.root) not in log
    if fault == "damage":
        (node.target / "harvest.db").write_bytes(b"synthetic")
        assert manual(node, pg, node.root.with_suffix(".accepted"))
        bundles.verify(node.target, digest)
        assert not list(node.spool.rglob("manifest.json"))


def winner(node, pg):
    target = node.target.with_name("2")
    target.mkdir(parents=True)
    (target / "harvest.db").write_bytes(b"winner")
    pg.digest = seal(SimpleNamespace(folder=target))
    return target


def manual(node, pg, attempt):
    with cluster._spool_fd(node.spool) as base:
        return cluster._clean_attempt(pg, node.plan, node.cfg, base, attempt.name)


def test_expired_writer_and_unrelated_worker(node, capsys):
    stale = node.root.rename(node.root.with_suffix(".stale"))
    other = leases.Lease(2, 1, 1, 1)
    pg = Queue()
    winner(node, pg)
    pg.done = False

    def clean(active):
        cluster.clean_marks(pg, node.plan, node.spool, active, node.cfg)

    clean([])
    assert not manual(node, pg, stale)
    with (node.marks / "lock").open("rb") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        pg.done = True
        clean([other])
        assert not manual(node, pg, stale)
        # A worker that slept through expiry can still finish writing its private spool.
        (stale / "result/harvest.db").write_bytes(b"awake")
    clean([node.lease, leases.Lease(1, 2, 1, 1)])
    assert (stale / "result/harvest.db").read_bytes() == b"awake"
    clean([other])
    assert stale.exists(), "stale attempts require explicit selection"
    assert manual(node, pg, stale)
    assert not stale.exists()
    log = capsys.readouterr().err
    assert "ordinal=1" in log and "bytes=" in log and str(node.root) not in log


@pytest.mark.parametrize("protected", ["sealed", "accepted", "symlink", "hardlink", "unknown"])
def test_retain_uncertain_or_protected_work(node, protected):
    pg = Queue()
    winner(node, pg)
    original = node.spool.parent / "original"
    original.write_bytes(b"keep")
    if protected == "sealed":
        seal(node)
    elif protected == "accepted":
        pg.artifact = 1
    elif protected == "symlink":
        (node.folder / "marks").symlink_to(original.parent, target_is_directory=True)
    elif protected == "hardlink":
        (node.folder / "harvest.db").unlink()
        (node.folder / "harvest.db").hardlink_to(original)
    else:
        (node.folder / "unknown").write_bytes(b"keep")
    stale = node.root.rename(node.root.with_suffix(".interrupted"))
    cluster.clean_marks(pg, node.plan, node.spool, [], node.cfg)
    assert not manual(node, pg, stale)
    assert (stale / "result/harvest.db").exists()
    assert original.read_bytes() == b"keep"


def test_journal_cleanup_requires_a_finished_ordinal(node):
    checkpoint = node.marks / "result/.unfinished" / ("a" * 64)
    checkpoint.mkdir(parents=True)
    (checkpoint / "windows.db").write_bytes(b"journal")
    pg = Queue()
    pg.done = False
    cluster.clean_marks(pg, node.plan, node.spool, [], node.cfg)
    assert (checkpoint / "windows.db").read_bytes() == b"journal"
    pg.done = True
    cluster.clean_marks(pg, node.plan, node.spool, [], node.cfg)
    assert not checkpoint.exists()
    assert (node.marks / "lock").is_file()


def test_seal_arriving_during_lease_recheck(node):
    stale = node.root.rename(node.root.with_suffix(".stale"))
    node.folder = stale / "result"

    class LateSeal(Queue):
        def execute(self, sql, params: tuple = ()):
            if "FOR UPDATE" in sql:
                seal(node)
            return super().execute(sql, params)

    pg = LateSeal()
    winner(node, pg)
    assert not manual(node, pg, stale)
    bundles.verify(node.folder, bundles.sha(node.folder / "manifest.json"))


def test_retain_linked_spool(node):
    stale = node.root.rename(node.root.with_suffix(".stale"))
    real = node.spool.rename(node.spool.with_name("other"))
    node.spool.symlink_to(real, target_is_directory=True)
    cluster.clean_marks(Queue(), node.plan, node.spool, [], node.cfg)
    assert (real / stale.name / "result/harvest.db").read_bytes() == b"synthetic"


def test_cleanup_preview(node, tmp_path, monkeypatch, capsys):
    stale = node.root.rename(node.root.with_suffix(".stale"))
    pg = Queue()
    target = winner(node, pg)
    monkeypatch.setattr(cluster, "connect", lambda cfg: nullcontext(pg))
    assert cli.main(["cluster", str(tmp_path / "settings"), "clean-preview"]) == 0
    assert (stale / "result/harvest.db").read_bytes() == b"synthetic"
    listing = capsys.readouterr().out
    assert "ordinal=1" in listing and "attempt=1-1.stale" in listing and "bytes=" in listing
    args = ["cluster", str(tmp_path / "settings"), "clean-attempt", "--attempt"]
    with pytest.raises(SystemExit):
        cli.main([*args, "../1-1.stale"])
    (target / "harvest.db").write_bytes(b"damaged")
    with pytest.raises(SystemExit):
        cli.main([*args, stale.name])
    assert stale.exists()
    (target / "harvest.db").write_bytes(b"winner")
    assert cli.main([*args, stale.name]) == 0
    assert not stale.exists()
