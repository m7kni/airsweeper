"""Works through recordings: prepares and examines each in a child process of its own.

A child that ends gives back all its memory. If it dies, only its recording is affected: the parent reads which step it
was in, leaves out the detector that killed it, and tries again.
"""

from __future__ import annotations

import fcntl
import os
import resource
import subprocess
import sys
import time
from collections.abc import Callable, Sequence
from contextlib import ExitStack
from dataclasses import dataclass, field
from pathlib import Path

from airsweeper import diagnostics, merge
from airsweeper.catalogue import Catalogue
from airsweeper.config import Config
from airsweeper.examine import Examiner, prepare
from airsweeper.packs import BandPlan
from airsweeper.receiver import mark
from airsweeper.reclaim import remove_oldest
from airsweeper.rf_health import RFHealth
from airsweeper.sigmf import Reader, archive_draft, meta_path, read_meta
from airsweeper.storage import Folder, adopt, finish_archive

STALL_S = 120.0
MERGE_S = 30.0
COMPARE_S = 600.0
SHORTEST_LIMIT_S = 300.0
PREPARE_MB = 1024
_DRAFT = "_AIRSWEEPER_ARCHIVE_DRAFT"
# each thread of the maths library sets aside memory that counts towards the limit, and gains little here
ONE_THREAD = {"OPENBLAS_NUM_THREADS": "1", "OMP_NUM_THREADS": "1"}


class Busy(Exception):
    """Another analyse process has this data folder."""


def running(folder: Folder) -> bool:
    """Whether an analyse process has this data folder."""
    try:
        with (folder.root / "analyse.lock").open("a") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    except OSError:
        return False
    return False


@dataclass(slots=True)
class _Child:
    process: subprocess.Popen[bytes]
    kind: str
    recording: int
    name: str
    limit: float
    mhz: float
    resources: ExitStack
    began: float = field(default_factory=time.monotonic)
    step: str = ""
    changed: float = field(default_factory=time.monotonic)
    killed: str = ""


class Analyser:
    def __init__(
        self,
        folder: Folder,
        config: Config,
        preparers: int = 1,
        examiners: int = 1,
        config_path: Path | None = None,
    ) -> None:
        self.folder = folder
        self.config = config
        self.config_path = config_path
        most = max(1, (os.cpu_count() or 2) - 1)
        self.preparers, self.examiners = min(preparers, most), min(examiners, most)
        # Retries run serially. An empty set means a parallel step failed,
        # so we do not yet know which detector (if any) to leave out.
        self.off: dict[int, set[str]] = {}
        self.children: list[_Child] = []
        self.jobs: dict[int, diagnostics.Activity] = {}
        self.said: str | None = None
        self.merge_pending = True  # recover results a child committed before the last stop
        self.merged_at = 0.0
        self.compare_pending = False
        self.compared_at = 0.0
        folder.make()
        self._lock = (folder.root / "analyse.lock").open("a")
        try:
            fcntl.flock(self._lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise Busy("another airsweeper is already analysing this folder") from error
        self.catalogue = Catalogue(folder.catalogue)
        self.rf_health = RFHealth()
        self.catalogue.put_back_running()
        self.damaged = adopt(folder, self.catalogue, keep_raw=config.storage.keep_raw)

    def close(self) -> None:
        for child in self.children:
            child.process.kill()
            child.process.wait()
            child.resources.close()
        self.children.clear()
        for active in self.jobs.values():
            active.error = "Interrupted"
            active.finish()
        self.jobs.clear()
        self.catalogue.status("analyse", "stopped")
        self.catalogue.put_back_running()
        self.catalogue.close()
        self._lock.close()

    def run(self, once: bool = False, *, on_analysed: Callable[[], None] | None = None) -> None:
        """Notify the caller after each successful examination when requested."""
        self._merge()
        while True:
            self._start("prepare", "ready", "preparing", self.preparers)
            self._start("examine", "prepared", "examining", self.examiners)
            self._say()
            self._merge()
            self._compare()
            if not self.children:
                if once:
                    return
                time.sleep(1.0)
            for child in list(self.children):
                self._watch(child, on_analysed)
            time.sleep(0.05)

    def _merge(self) -> None:
        """Rebuild signals once at start, then when results are pending: at idle or on a short interval."""
        if not self.merge_pending or (
            self.children and time.monotonic() - self.merged_at < MERGE_S
        ):
            return
        with self.catalogue.transaction():
            merge.recompute(self.catalogue.db)
        self.merge_pending = False
        self.merged_at = time.monotonic()
        self.compare_pending = True

    def _compare(self) -> None:
        """Compare slices after a merge: at once when idle, else now and then."""
        if self.merge_pending or not self.compare_pending:
            return
        if self.children and time.monotonic() - self.compared_at < COMPARE_S:
            return
        mark(self.catalogue)
        self.compare_pending = False
        self.compared_at = time.monotonic()

    def _say(self) -> None:
        """Tell the page what is being worked on, when that has changed."""
        places = sorted({child.mhz for child in self.children})
        said = " and ".join(f"{mhz:.2f}" for mhz in places)
        if said != self.said:
            self.said = said
            self.catalogue.status(
                "analyse", "working" if said else "waiting", said and f"{said} MHz"
            )

    def _start(self, kind: str, state: str, running_state: str, most: int) -> None:
        while sum(child.kind == kind for child in self.children) < most:
            row = self.catalogue.claim(state, running_state)
            if row is None:
                return
            limit = max(SHORTEST_LIMIT_S, self.config.analysis.time_factor * row["seconds"])
            argv = [sys.executable, "-m", "airsweeper", "_job", kind, row["name"]]
            argv += ["--data", str(self.folder.root), "--country", self.config.country]
            argv += ["--limit", str(limit), "--recording", str(row["id"])]
            if self.config_path:
                argv += ["--config", str(self.config_path)]
            if path := self.config.bandplan_file(self.folder.root):
                argv += ["--bandplan", str(path)]
            if row["id"] in self.off:
                argv.append("--serial")
                for name in sorted(self.off[row["id"]]):
                    argv += ["--off", name]
            parent = diagnostics.token()
            if parent:
                from airsweeper import telemetry

                if row["id"] not in self.jobs:
                    job = telemetry.start(row["name"] + ".sigmf-meta", parent=parent)
                    self.jobs[row["id"]] = diagnostics.Activity(job, seconds=row["seconds"])
                active = self.jobs[row["id"]]
                active.job.phase("transform" if kind == "prepare" else "decode")
                parent = active.job.token
            env = os.environ | ONE_THREAD | diagnostics.child_env(parent)
            with ExitStack() as resources:
                inherited: tuple[int, ...] = ()
                if kind == "prepare":
                    # Keep ownership here: a killed writer cannot run its own cleanup.
                    fd, path = resources.enter_context(archive_draft(self.folder.recordings))
                    inherited = (fd,)
                    env[_DRAFT] = f"{fd}:{path.name}"
                process = subprocess.Popen(
                    argv, stdin=subprocess.DEVNULL, env=env, pass_fds=inherited
                )
                mhz = row["centre_hz"] / 1e6
                self.children.append(
                    _Child(process, kind, row["id"], row["name"], limit, mhz, resources.pop_all())
                )

    def _watch(self, child: _Child, on_analysed: Callable[[], None] | None = None) -> None:
        code = child.process.poll()
        path = step_path(self.folder, child.name, child.kind)
        try:
            said = path.read_text()
        except OSError:
            said = ""
        if code is None:
            now = time.monotonic()
            if said != child.step:
                child.step, child.changed = said, now
            if now - child.changed > STALL_S or now - child.began > 1.5 * child.limit + STALL_S:
                child.killed = "took too long"
                child.process.kill()
            return
        self.children.remove(child)
        child.resources.close()
        if child.kind == "examine":
            path.with_suffix(".parallel").unlink(missing_ok=True)
        if active := self.jobs.get(child.recording):
            duration = time.monotonic() - child.began
            active.job.child(sys.executable, duration, code)
            active.job.stage("transform" if child.kind == "prepare" else "decode", duration)
            if code or child.kind == "examine":
                if code:
                    active.error = "Signal" if code < 0 else "ExitCode"
                    active.reported = code > 0
                self.jobs.pop(child.recording).finish()
        path.unlink(missing_ok=True)
        if code == 0:
            self.off.pop(child.recording, None)
            if child.kind == "prepare":
                self.catalogue.set_state(child.recording, "prepared")
                meta = read_meta(meta_path(self.folder.recordings, child.name))
                size = (self.folder.recordings / meta.file).stat().st_size
                self.catalogue.add_recording(meta, size)
                if problem := finish_archive(self.folder, meta, self.config.storage.keep_raw):
                    self.damaged.append(problem)
                    print(problem, file=sys.stderr)
                    self.catalogue.set_state(child.recording, "failed")
                    return
            else:
                self.merge_pending = True  # even an empty re-analysis may remove old signals
                self.rf_health.publish(self.catalogue, child.recording, analysed=True)
                if on_analysed is not None:
                    on_analysed()
            remove_oldest(self.folder, self.config, self.catalogue)
            return
        step = said.split("|", 1)[-1]
        why = child.killed or ("was killed" if code < 0 else "failed")
        if child.kind == "examine" and (
            step.startswith("detector:") or (step == "parallel" and child.recording not in self.off)
        ):
            off = self.off.setdefault(child.recording, set())
            if step.startswith("detector:"):
                off.add(step.removeprefix("detector:"))
            diagnostics.log("retry", "Disabled" if off else None, code=code)
            self.catalogue.db.execute(
                "UPDATE recording SET state = 'prepared' WHERE id = ?", (child.recording,)
            )
            return
        back = "ready" if child.kind == "prepare" else "prepared"
        message = f"{child.kind}: {step or 'start'} {why}"
        if (
            child.kind == "prepare"
            and (self.folder.recordings / f"{child.name}.sigmf-data").exists()
        ):
            message += f"; kept original {child.name}.sigmf-data"
            print(message, file=sys.stderr)
        self.catalogue.failed(child.recording, back, message)


def step_path(folder: Folder, name: str, kind: str) -> Path:
    return folder.working / f"{name}.{kind}"


def job(
    folder: Folder,
    kind: str,
    name: str,
    recording: int,
    plan: BandPlan,
    limit: float,
    off: Sequence[str],
    config: Config,
    *,
    serial: bool = False,
) -> None:
    """The whole life of a child process."""

    megabytes = PREPARE_MB if kind == "prepare" else config.analysis.memory_mb
    resource.setrlimit(resource.RLIMIT_DATA, (megabytes * 2**20, megabytes * 2**20))
    os.nice(5)
    path = step_path(folder, name, kind)
    count = 0

    def step(what: str) -> None:
        nonlocal count
        count += 1
        if what == "parallel":
            # The helper could kill this process during a progress write.
            # Leave the previous marker readable until the new one is complete.
            temporary = path.with_suffix(".parallel")
            temporary.write_text(f"{count}|{what}")
            temporary.replace(path)
        else:
            path.write_text(f"{count}|{what}")

    last, reported = "", 0.0

    def progress(phase: str) -> None:
        # Coalesce fast survey rows and preparation blocks, never detector steps.
        nonlocal last, reported
        coalesce = kind == "prepare" or phase == "survey"
        now = time.monotonic()
        if not coalesce or phase != last or now - reported >= 0.25:
            step(phase)
            last, reported = phase, now

    step("start")
    with diagnostics.phase("load"):
        meta = read_meta(meta_path(folder.recordings, name))
    if kind == "prepare":
        draft = None
        if given := os.environ.pop(_DRAFT, None):
            fd, filename = given.split(":", 1)
            if Path(filename).name != filename or not filename.endswith(".zst.tmp"):
                raise ValueError("invalid temporary archive name")
            draft = (int(fd), folder.recordings / filename)
        with diagnostics.phase("transform"):
            prepare(
                folder.root,
                meta,
                config.storage.lossless,
                keep_raw=config.storage.keep_raw,
                step=progress,
                draft=draft,
            )
        return
    with Reader(folder.recordings, meta) as reader:
        analysis = Examiner(
            reader,
            plan=plan,
            country=config.country,
            store_content_for=config.content.store_for,
            off=off,
            serial=serial,
            step=progress,
            deadline=time.monotonic() + limit,
        ).run()
    step("store")
    with diagnostics.phase("write"):
        catalogue = Catalogue(folder.catalogue)
        catalogue.store(recording, analysis, recompute=False)
        catalogue.close()
        if op := diagnostics.current():
            op.job.rows(len(analysis.observations))
