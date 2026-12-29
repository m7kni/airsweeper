"""Schedule a finite watchlist across the currently available tuners."""

from __future__ import annotations

import tomllib
from collections.abc import Callable, Iterator, Sequence
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from airsweeper.config import read_table
from airsweeper.sigmf import Meta
from airsweeper.sources.base import SourceError
from airsweeper.sources.recording_session import RecordingSession
from airsweeper.sources.session import SessionConfig, SourceSession
from airsweeper.sources.synthetic_session import SyntheticStream


class IncompatibleTuning(SourceError):
    """A receiver cannot take this watch but may still take another one."""


@dataclass(frozen=True)
class Tuner:
    """An inventory entry. Reserved and pinned radios never take sweep work."""

    label: str
    antenna: str
    gain: float | None = None
    reserved: bool = False
    pinned: bool = False


@dataclass(frozen=True)
class Watch:
    """A fixed tuning and optional restrictions which also apply on retry."""

    centre_hz: int
    rate_hz: int
    chunks: int
    radios: tuple[str, ...] = ()
    antenna: str = ""
    gain: float | None = None

    def allows(self, radio: Tuner) -> bool:
        return (
            not radio.pinned
            and not radio.reserved
            and (not self.radios or radio.label in self.radios)
            and (not self.antenna or self.antenna == radio.antenna)
        )


@dataclass(frozen=True)
class Watchlist:
    tuner: tuple[Tuner, ...]
    watch: tuple[Watch, ...]


type Discover = Callable[[], Sequence[Tuner]]
type Start = Callable[[Tuner, SessionConfig], SourceSession]


def _capture(job: Watch, radio: Tuner, start: Start, folder: Path, synthetic: bool) -> Meta:
    gain = radio.gain if job.gain is None else job.gain
    config = SessionConfig(job.centre_hz, job.rate_hz, gain if gain is not None else 0)
    session = start(radio, config)
    try:
        clip = RecordingSession(
            session,
            config,
            epoch=datetime.now(UTC),
            synthetic=synthetic,
            pre_trigger_s=0,
            label=radio.label,
        )
        clip.start_recording(folder)
        for _ in range(job.chunks):
            next(clip)
        # A receiver failing on stop must not publish and then retry a completed slice.
        try:
            session.stop()
        except BaseException:
            clip.abort()
            raise
        meta = clip.stop_recording()
        if meta is None:
            raise SourceError("empty recording")
        return meta
    finally:
        session.stop()


def sweep(
    jobs: Sequence[Watch],
    discover: Discover,
    start: Start,
    folder: Path,
    *,
    synthetic: Callable[[Tuner], bool] = lambda tuner: True,
    workers: int = 1,
) -> Iterator[tuple[Tuner, Meta]]:
    """Rescan between slices. A failed tuner stays out for this pass.

    A slice is complete only after metadata publication. Disk errors abort the
    pass rather than exhausting good radios. The source must report a timeout
    or unplug as SourceError, never as a successful short read.
    """
    failed: dict[str, str] = {}
    incompatible: set[tuple[int, str]] = set()
    last = ""
    pending = dict(enumerate(jobs))
    active: dict[Future[Meta], tuple[int, Tuner]] = {}
    for index, job in pending.items():
        if job.chunks < 1 or job.centre_hz <= 0 or not 1000 <= job.rate_hz <= 1_000_000_000:
            raise ValueError(f"invalid tuning or chunk count for watch {index}")
    with ThreadPoolExecutor(max_workers=workers) as executor:
        while pending or active:
            pool = discover()
            labels = [r.label for r in pool]
            if len(set(labels)) != len(labels) or not all(labels):
                raise ValueError("tuner labels must be distinct and non-empty")
            turn = labels.index(last) + 1 if last in labels else 0
            busy = {r.label for _, r in active.values()}
            for radio in (*pool[turn:], *pool[:turn]):
                if len(active) == workers or not pending:
                    break
                if radio.label in failed or radio.label in busy:
                    continue
                chosen = next(
                    (
                        i
                        for i, job in pending.items()
                        if (i, radio.label) not in incompatible and job.allows(radio)
                    ),
                    None,
                )
                if chosen is not None:
                    last = radio.label
                    task = executor.submit(
                        _capture, pending.pop(chosen), radio, start, folder, synthetic(radio)
                    )
                    active[task] = (chosen, radio)
            if not active:
                detail = "; ".join(f"{key}: {why}" for key, why in failed.items())
                raise SourceError(
                    f"watch {next(iter(pending))}: no eligible tuner"
                    + (f" ({detail})" if detail else "")
                )
            done, _ = wait(active, return_when=FIRST_COMPLETED)
            for task in done:
                index, radio = active.pop(task)
                try:
                    meta = task.result()
                except SourceError as error:
                    if isinstance(error, IncompatibleTuning):
                        incompatible.add((index, radio.label))
                    else:
                        failed[radio.label] = str(error)
                    pending = {index: jobs[index], **pending}
                else:
                    yield radio, meta


def load_watchlist(path: Path) -> Watchlist:
    """Read strict watchlist settings before opening any receiver."""
    with path.open("rb") as data:
        raw = tomllib.load(data)
    # read_table maps every 'radios' field to the main config's [[radio]].
    # A watch instead names a list of labels under the plural key.
    if isinstance(watches := raw.get("watch"), list):
        for table in watches:
            if isinstance(table, dict):
                if "radio" in table:
                    raise ValueError("use radios for the watch label list")
                if "radios" in table:
                    if not table["radios"]:
                        raise ValueError("a watch radios list cannot be empty")
                    table["radio"] = table.pop("radios")
    plan = read_table(Watchlist, raw, "watchlist")
    if not plan.watch:
        raise ValueError("empty watchlist")
    return plan


def run_watchlist(path: Path, folder: Path, carrier_hz: int) -> Iterator[tuple[Tuner, Meta]]:
    """Use invented tuners only. No physical discovery or network access."""
    plan = load_watchlist(path)
    source = SyntheticStream(carrier_hz)
    yield from sweep(
        plan.watch, lambda: plan.tuner, lambda radio, config: source.start(config), folder
    )
