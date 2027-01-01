"""Records the slices of a plan with one radio. Imports nothing from the analysis."""

from __future__ import annotations

import json
import os
import time
from collections.abc import Callable, Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from pathlib import Path
from typing import cast

import numpy as np
from scipy import fft

from airsweeper import diagnostics, telemetry
from airsweeper.analyse import running
from airsweeper.catalogue import Catalogue
from airsweeper.config import Config, ConfigError, PassPlan, Radio
from airsweeper.plan import BACKLOG, BYTES, GAIN_TEST_S, Slice, parts, slices
from airsweeper.reclaim import remove_oldest
from airsweeper.reductions import GAIN_ERROR, Reductions, configured, rf_steps
from airsweeper.rf_health import RFHealth
from airsweeper.sigmf import DTYPES, FULL_SCALE, Meta, recording_name, sync_folder, write_meta
from airsweeper.sources import Locked, shared
from airsweeper.sources.base import Capture, RadioInfo, Source, SourceError
from airsweeper.sources.stay import Stay
from airsweeper.storage import Folder, lacks_room

TRIES = 3
MAX_LOSS_SHARE = 0.001
CLIPPED = 1e-4


def _normalised(path: Path, format_: str, full_scale: float) -> NDFloat:
    raw = np.fromfile(path, DTYPES[format_]).astype(np.float32)
    if format_ == "cu8":
        raw -= 127.5
    raw /= full_scale or FULL_SCALE[format_]
    return raw


def judge(path: Path, format_: str, full_scale: float = 0.0) -> tuple[float, NDFloat]:
    """Share of clipped values, and the averaged spectrum in dB, of a short capture."""
    return _spectrum(_normalised(path, format_, full_scale))


def _spectrum(raw: NDFloat) -> tuple[float, NDFloat]:
    clipped = float(np.mean(np.abs(raw) >= 0.985)) if raw.size else 1.0
    size = 4096
    iq = raw[: raw.size // (2 * size) * 2 * size].view(np.complex64).reshape(-1, size)
    if not len(iq):
        return 1.0, np.zeros(size)
    power = np.mean(np.abs(fft.fft(iq * np.hanning(size).astype(np.float32))) ** 2, axis=0)
    return clipped, 10 * np.log10(power + 1e-20)


type NDFloat = np.ndarray


def _signal_above_noise(raw: NDFloat) -> float | None:
    # The analogue stages can overload before the ADC clips (-15 dBFS RMS).
    # I and Q together make one sample.
    if not raw.size or 2 * float(np.vdot(raw, raw)) / raw.size > 10 ** (-15 / 10):
        return None
    clipped, spectrum = _spectrum(raw)
    if clipped > CLIPPED:
        return None
    peak = np.partition(spectrum, -3)[-3:]
    return float(np.mean(peak) - np.median(spectrum))


def _probe_reductions(source: Locked, info: RadioInfo, item: Slice, path: Path) -> Reductions:
    steps = rf_steps(info.rsp_model, item.centre_hz, hiz=info.rsp_hiz)
    # A larger RF index need not mean more attenuation. Include IF in the
    # ordering too, and collapse duplicates on models with few RF steps.
    candidates = {Reductions(0, db) for db in (50, 40, 30)}
    for target in (32, 20, 12):
        nearest = min(steps, key=lambda step: abs(steps[step] - target))
        candidates.add(Reductions(nearest, 40))
    ordered = sorted(
        candidates, key=lambda c: (steps[c.rfgr] + (c.ifgr or 0), c.rfgr), reverse=True
    )
    scores: dict[Reductions, float] = {}
    for choice in ordered:
        try:
            source.capture(item.centre_hz, item.rate_hz, GAIN_TEST_S, choice, path)
            score = _signal_above_noise(_normalised(path, info.format, info.full_scale))
        finally:
            path.unlink(missing_ok=True)
        if score is not None:
            scores[choice] = score
    if not scores:
        raise SourceError("no usable SDRplay gain probe; try more attenuation")
    best = max(scores.values())
    starting = configured({})
    if best < 6 and starting in scores:
        return starting
    return next(choice for choice, score in scores.items() if score >= best - 1)


def choose_gain(source: Source, info: RadioInfo, item: Slice, path: Path) -> float:
    """The lowest scalar gain within 1 dB of the best signal-to-noise ratio without clipping."""
    steps = [info.gains[round(i)] for i in np.linspace(0, len(info.gains) - 1, 6)]
    results: list[tuple[float, float, NDFloat]] = []
    for gain in steps:
        source.capture(item.centre_hz, item.rate_hz, GAIN_TEST_S, gain, path)
        clipped, spectrum = judge(path, info.format, info.full_scale)
        path.unlink(missing_ok=True)
        if clipped > CLIPPED and results:
            break  # more gain only clips more
        results.append((gain, clipped, spectrum))
    strongest = np.argsort(results[-1][2] - np.median(results[-1][2]))[-40:]
    over = [float(np.mean(s[strongest]) - np.median(s)) for _, _, s in results]
    if max(over) < 6:
        return results[len(results) // 2][0]
    best = max(over)
    return next(gain for (gain, _, _), ratio in zip(results, over, strict=True) if ratio > best - 1)


class Recorder:
    def __init__(
        self,
        folder: Folder,
        config: Config,
        radio: Radio,
        everyone: Sequence[tuple[Radio, RadioInfo]],
        source: Source,
        say: Callable[[str], None] = print,
    ) -> None:
        self.folder, self.config, self.radio, self.source = folder, config, radio, source
        self.everyone = everyone
        self.info = next(info for other, info in everyone if other.label == radio.label)
        self.say = say
        folder.make()
        self.catalogue = Catalogue(folder.catalogue)
        self.rf_health = RFHealth()
        self.metrics = telemetry.RecorderMetrics()
        self.catalogue.radio(radio.label, radio.driver)
        for path in folder.recordings.glob(f"*_{radio.label}.part"):
            path.unlink()  # a capture that never finished; the plan repeats it

    def run(
        self,
        passes: Sequence[PassPlan],
        *,
        on_recorded: Callable[[int, int], None] | None = None,
    ) -> None:
        """Report each new recording's place and total within its pass when requested."""
        finished = False
        try:
            for plan in passes:
                self._pass(plan, on_recorded)
            self._status("finished", "every pass is recorded")
            self.catalogue.close()
            finished = True
        finally:
            self.metrics.state("finished" if finished else "interrupted")

    def _status(self, state: str, detail: str) -> None:
        self.catalogue.status(f"record:{self.radio.label}", state, detail)

    def _open_pass(
        self, plan: PassPlan, everything: list[Slice]
    ) -> tuple[int, set[tuple[str, int, int, int]]]:
        options = asdict(plan)
        if not plan.aviation:
            del options["aviation"]  # Match unfinished passes from before this option existed.
        # The page needs the current slice count, but it is not the identity of a pass.
        drivers = {radio.label: radio.driver for radio, _ in self.everyone}
        radios = {
            item.radio: {
                "driver": drivers[item.radio],
                "gain": item.gain,
                "rate_hz": item.rate_hz,
                "usable_hz": item.usable_hz,
            }
            for item in everything
        }
        settings = json.dumps(
            {"pass": options, "slices": len(everything), "radios": radios}, sort_keys=True
        )
        # JSON stores ranges as lists, not tuples.
        wanted = json.loads(settings)["pass"]
        with self.catalogue.transaction():
            for row in self.catalogue.rows(
                "SELECT id, settings FROM pass WHERE name = ? AND finished IS NULL ORDER BY id DESC",
                (plan.name,),
            ):
                if row["settings"] == settings:
                    return row["id"], self.catalogue.recorded(row["id"])
                old = json.loads(row["settings"])
                if old.get("pass") != wanted:
                    continue
                # A changed receiver with no recordings yet is harmless. Once used, the
                # same key cannot hold a different capture (rate is not in the unique key).
                previous = old.get("radios", {})
                recorded = set()
                for label, centre, visit, part, rate, width in self.catalogue.db.execute(
                    "SELECT radio.label, centre_hz, visit, part, rate_hz, usable_hz FROM recording"
                    " JOIN radio ON radio.id = recording.radio WHERE pass = ?",
                    (row["id"],),
                ):
                    current = radios.get(label)
                    if current and (
                        current["rate_hz"] != rate
                        or current["usable_hz"] != width
                        or (label in previous and previous[label] != current)
                    ):
                        break
                    recorded.add((label, centre, visit, part))
                else:
                    updated = old | {"slices": len(everything), "radios": previous | radios}
                    self.catalogue.db.execute(
                        "UPDATE pass SET settings = ? WHERE id = ?",
                        (json.dumps(updated, sort_keys=True), row["id"]),
                    )
                    return row["id"], recorded
        pass_id = self.catalogue.open_pass(plan.name, settings)
        return pass_id, self.catalogue.recorded(pass_id)

    def _pass(self, plan: PassPlan, on_recorded: Callable[[int, int], None] | None) -> None:
        # Under "run" the supervisor already printed the coverage warnings.
        everything = slices(plan, self.everyone, warn=None if shared() else self.say)
        pass_id, recorded = self._open_pass(plan, everything)
        mine = [item for item in everything if item.radio == self.radio.label]
        lengths = parts(plan.seconds)
        gains: dict[int, float | Reductions] = {}
        total = len(mine) * plan.visits * len(lengths)
        at = 0
        for visit in range(plan.visits):
            for item in mine:
                first = at

                def where(part: int, first: int = first, item: Slice = item) -> str:
                    return f"{plan.name}: {first + part + 1} of {total}, {item.centre_hz / 1e6:.3f} MHz"

                todo = [
                    part
                    for part in range(len(lengths))
                    if (self.radio.label, item.centre_hz, visit, part) not in recorded
                ]
                for part in self._stays(plan, pass_id, item, visit, lengths, todo, gains, where):
                    recorded.add((self.radio.label, item.centre_hz, visit, part))
                    if on_recorded is not None:
                        on_recorded(first + part + 1, total)
                for part, seconds in enumerate(lengths):
                    at += 1
                    key = (self.radio.label, item.centre_hz, visit, part)
                    diagnostics.waiting(total - at)
                    if key in recorded:
                        if part not in todo:
                            diagnostics.log("skip", "AlreadyDone")
                        continue
                    self._wait_for_room(
                        item, seconds if item.centre_hz in gains else item.capture_seconds(seconds)
                    )
                    self._status("recording", where(part))
                    with (
                        diagnostics.operation(None, diagnostics.token()),
                        diagnostics.phase("capture"),
                    ):
                        self._one(plan, pass_id, item, visit, part, seconds, gains)
                    recorded.add(key)
                    if on_recorded is not None:
                        on_recorded(at, total)
        # Peers may have committed since we started. Old assignments still have rows,
        # but they cannot stand in for any of the current plan's recordings.
        recorded = self.catalogue.recorded(pass_id)
        if all(
            (item.radio, item.centre_hz, visit, part) in recorded
            for item in everything
            for visit in range(plan.visits)
            for part in range(len(lengths))
        ):
            self.catalogue.finish_pass(pass_id)

    def _stays(
        self,
        plan: PassPlan,
        pass_id: int,
        item: Slice,
        visit: int,
        lengths: Sequence[float],
        todo: Sequence[int],
        gains: dict[int, float | Reductions],
        where: Callable[[int], str],
    ) -> Iterator[int]:
        """Record a long visit without stopping the radio between its files. Yields each saved part.

        A lost sample is noted, not recorded again: a second try would stop the radio and lose far more.
        """
        # Parts that an interrupted run left out may not be next to each other.
        left = list(todo) if getattr(self.source, "stays", False) else []
        failures = 0
        while len(left) > 1:
            run = [part for i, part in enumerate(left) if part == left[0] + i]
            if len(run) == 1:
                del left[0]  # the caller records it on its own
                continue
            seconds = lengths[run[0]]
            self._wait_for_room(
                item, seconds if item.centre_hz in gains else item.capture_seconds(seconds)
            )
            try:
                for part in self._stream(plan, pass_id, item, visit, lengths, run, gains, where):
                    left.remove(part)
                    failures = 0
                    yield part
            except SourceError as error:
                failures += 1
                self.metrics.state("retrying")
                self._status("retrying", str(error))
                if failures == TRIES:
                    raise
                diagnostics.log("retry", error)
                time.sleep(2.0 * failures)

    def _stream(
        self,
        plan: PassPlan,
        pass_id: int,
        item: Slice,
        visit: int,
        lengths: Sequence[float],
        run: Sequence[int],
        gains: dict[int, float | Reductions],
        where: Callable[[int], str],
    ) -> Iterator[int]:
        if item.centre_hz not in gains:
            gains[item.centre_hz] = self._gain(item)
        gain = cast(float, gains[item.centre_hz])
        unit = BYTES[self.info.format]
        counts = [round(lengths[part] * item.rate_hz) for part in run]
        paths = [self.folder.recordings / f"stay{part}_{self.radio.label}.part" for part in run]
        source = cast(Locked, self.source)
        before = ""

        def status(part: int) -> None:
            self.metrics.state("recording", frequency=item.centre_hz, sample_rate=item.rate_hz)
            self._status("recording", where(part))

        try:
            with Stay(paths, counts, item.rate_hz, unit) as stay, ThreadPoolExecutor(1) as pool:
                seconds = sum(counts) / item.rate_hz
                status(run[0])
                job = pool.submit(
                    source.capture,
                    item.centre_hz,
                    item.rate_hz,
                    seconds,
                    gain,
                    paths[0],
                    stay=stay,
                )
                try:
                    captures = stay.captures(job)
                    for part, path, count in zip(run, paths, counts, strict=True):
                        with (
                            diagnostics.operation(None, diagnostics.token()),
                            diagnostics.phase("capture"),
                        ):
                            got = next(captures)
                            before = self._keep(
                                plan, pass_id, item, visit, part, count, got, path, gain, before
                            )
                        yield part
                        if part == run[-1]:
                            break
                        status(part + 1)
                        wanted = lengths[part + 1] * item.rate_hz * unit
                        if lacks_room(self.folder, self.config, wanted):
                            remove_oldest(self.folder, self.config, self.catalogue, wanted)
                            if lacks_room(self.folder, self.config, wanted):
                                return  # the next try waits for room
                finally:
                    stay.stop()
        finally:
            for path in paths:
                path.unlink(missing_ok=True)

    def _gain(self, item: Slice) -> float | Reductions:
        path = self.folder.recordings / f"gain_{self.radio.label}.part"
        if self.radio.driver == "sdrplay":
            if self.radio.gain != "auto" or item.gain != "auto":
                raise ConfigError(GAIN_ERROR)
            if self.radio.agc or self.radio.gains:
                return configured(self.radio.gains, agc=bool(self.radio.agc))
            return _probe_reductions(cast(Locked, self.source), self.info, item, path)
        if (
            self.radio.agc
            or self.radio.gains
            or self.radio.driver == "ka9q"
            or self.radio.direct_sampling
        ):
            # These modes replace the overall gain. Do not run manual gain probes.
            return 0.0
        if isinstance(item.gain, int | float):
            return float(item.gain)
        try:
            return choose_gain(self.source, self.info, item, path)
        finally:
            path.unlink(missing_ok=True)

    def _wait_for_room(self, item: Slice, seconds: float) -> None:
        wanted = item.rate_hz * seconds * BYTES[self.info.format]
        paused = False
        while True:
            why = lacks_room(self.folder, self.config, wanted, paused)
            if why and remove_oldest(self.folder, self.config, self.catalogue, wanted):
                why = lacks_room(self.folder, self.config, wanted, paused)
            waiting = self.catalogue.count("ready", self.radio.label)
            if why is None and waiting >= BACKLOG and running(self.folder):
                why = "waiting for earlier recordings to be compressed"
            if why is None:
                return
            if not paused:
                self.say(f"{self.radio.label}: paused, {why}")
            paused = True
            self.metrics.state("paused")
            self._status("paused", why)
            time.sleep(2.0)

    def _one(
        self,
        plan: PassPlan,
        pass_id: int,
        item: Slice,
        visit: int,
        part: int,
        seconds: float,
        gains: dict[int, float | Reductions],
    ) -> None:
        wanted = round(seconds * item.rate_hz)
        best: tuple[Capture, Path] | None = None
        base = self.folder.recordings
        for attempt in range(TRIES):
            self.metrics.state("recording", frequency=item.centre_hz, sample_rate=item.rate_hz)
            path = base / f"try{attempt}_{self.radio.label}.part"
            try:
                # A gain probe can overflow too. Keep a completed choice across retries and visits.
                if item.centre_hz not in gains:
                    gains[item.centre_hz] = self._gain(item)
                gain = gains[item.centre_hz]
                if isinstance(gain, Reductions):
                    got = cast(Locked, self.source).capture(
                        item.centre_hz, item.rate_hz, seconds, gain, path
                    )
                else:
                    got = self.source.capture(item.centre_hz, item.rate_hz, seconds, gain, path)
            except SourceError as error:
                path.unlink(missing_ok=True)
                self.metrics.state("retrying")
                self._status("retrying", str(error))
                if attempt == TRIES - 1 and best is None:
                    raise
                diagnostics.log("retry", error)
                time.sleep(2.0 * (attempt + 1))
                continue
            missing = _missing(got, wanted)
            if best is None or missing < _missing(best[0], wanted):
                if best:
                    best[1].unlink(missing_ok=True)
                best = (got, path)
            else:
                path.unlink(missing_ok=True)
            # time alone proves nothing: the last samples can come late without any loss
            slow = got.dropped is None and got.elapsed > 1.02 * seconds + 0.5
            if missing <= MAX_LOSS_SHARE * wanted and not slow:
                break
        assert best is not None
        got, path = best
        self._keep(plan, pass_id, item, visit, part, wanted, got, path, gains[item.centre_hz])

    def _keep(
        self,
        plan: PassPlan,
        pass_id: int,
        item: Slice,
        visit: int,
        part: int,
        wanted: int,
        got: Capture,
        path: Path,
        requested: float | Reductions,
        follows: str = "",
    ) -> str:
        """Turn finished samples into a recording and hand it to the analysis. Returns its name."""
        base = self.folder.recordings
        fallback = None if isinstance(requested, Reductions) else requested
        name = recording_name(got.start, item.centre_hz, self.radio.label)
        with path.open("rb+") as handle:
            os.fsync(handle.fileno())
        path.replace(base / f"{name}.sigmf-data")
        sync_folder(base)
        meta = Meta(
            name=name,
            format=self.info.format,
            full_scale=self.info.full_scale,
            rf_chain=got.rf_chain,
            global_index=got.global_index,
            rate_hz=item.rate_hz,
            centre_hz=item.centre_hz,
            samples=got.samples,
            start=got.start.isoformat(timespec="milliseconds").replace("+00:00", "Z"),
            file=f"{name}.sigmf-data",
            radio=self.radio.label,
            usable_hz=item.usable_hz,
            gain=got.gain if got.gain is not None else fallback,
            dropped=got.dropped,
            gaps=got.gaps,
            pass_name=plan.name,
            visit=visit,
            part=part,
            follows=follows,
            synthetic=self.radio.driver == "synthetic",
            driver="" if self.radio.driver == "synthetic" else self.radio.driver,
            antenna_type=self.radio.antenna_type,
            acq_scale_factor=self.radio.acq_scale_factor,
            attenuation_db=self.radio.attenuation_db,
        )
        write_meta(base, meta)
        size = (base / meta.file).stat().st_size
        recording = self.catalogue.add_recording(meta, size, self.radio.driver, pass_id)
        self.metrics.saved(meta.seconds, size, _missing(got, wanted))
        self.rf_health.publish(self.catalogue, recording)
        if op := diagnostics.current():
            op.seconds = meta.seconds
        return name


def _missing(got: Capture, wanted: int) -> int:
    return wanted - got.samples + (got.dropped or 0)
