"""Steps 1 to 7 for one recording. Runs inside a child process; see analyse.py."""

from __future__ import annotations

import os
import time
from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextvars import ContextVar, copy_context
from copy import copy
from dataclasses import replace
from pathlib import Path
from threading import Lock

from airsweeper import __version__, candidates, diagnostics, packs, survey
from airsweeper.catalogue import Analysis, Observed
from airsweeper.channel import WIDEST_HZ, Channel, Channeliser, measure
from airsweeper.detectors import detectors, missing_programs
from airsweeper.detectors.artefact import CLIPPED, Artefacts
from airsweeper.detectors.base import Context, Detector, Inventory, SliceSubject, ToolError
from airsweeper.detectors.burst_formats import LENGTH_FORMAT, BurstFormats
from airsweeper.detectors.ieee802154 import MAX_FRAME_S as IEEE802154_MAX_FRAME_S
from airsweeper.detectors.srd import CheckedFsk
from airsweeper.model import Candidate, Certainty, Finding, Measurements, Span, overlap_s
from airsweeper.naming import Named, check, from_findings
from airsweeper.packet_spec import PacketTrials
from airsweeper.sigmf import Meta, Reader, archive, known_loss
from airsweeper.storage import survey_path
from airsweeper.survey import Survey, make_survey
from airsweeper.taxonomy import Taxonomy, load

type Step = Callable[[str], None]
type _PairedChecks = dict[int, tuple[float, tuple[str, ...]]]

_paired_checks: ContextVar[tuple[Examiner, _PairedChecks] | None] = ContextVar(
    "sweep_paired_checks", default=None
)

# A second set of temporary arrays costs too much on small batches and wide channels.
PARALLEL_BATCH_BYTES = 128 * 2**20
PARALLEL_SAMPLES = 1_000_000
HELPER_DETECTORS = frozenset(
    {"burst-formats", "fourfsk", "packet-fec", "sondes", "srd", "telemetry"}
)

# Checked signals whose two tones can straddle a separate narrow one. The channels in
# between establish their own evidence before the tone lobes are hidden.
PAIRED_FSK = "fsk-9600-crc8"
WIDE_TONES = frozenset({"fsk-24100", PAIRED_FSK})


def prepare(
    folder: Path,
    meta: Meta,
    lossless: bool,
    *,
    keep_raw: bool = False,
    step: Step | None = None,
    draft: tuple[int, Path] | None = None,
) -> Meta:
    """Survey the raw samples and archive them."""
    recordings = folder / "recordings"
    with Reader(recordings, meta) as reader:
        if step:
            step("survey")
        found = make_survey(reader, burst_map=False, step=step)
    path = survey_path(folder, meta.name)
    path.parent.mkdir(parents=True, exist_ok=True)
    found.save(path)
    if step:
        step("archive")
    return archive(
        recordings, meta, found.noise_rms(), lossless, keep_raw=keep_raw, step=step, draft=draft
    )


def _on_clock(row: Observed, number: int, offset: float, share: float) -> Observed:
    """Translate local detector times to stored time, without filling in lost samples."""

    def shift(candidate: Candidate) -> Candidate:
        spans = tuple(Span(s.start + offset, s.stop + offset) for s in candidate.spans)
        # The survey measures duty before it limits the number of stored spans.
        return replace(candidate, id=number, spans=spans, duty=candidate.duty * share)

    findings = []
    for finding in row.findings:
        evidence = finding.evidence
        if evidence and evidence.candidate:
            finding = replace(
                finding, evidence=replace(evidence, candidate=shift(evidence.candidate))
            )
        findings.append(finding)
    return replace(row, candidate=shift(row.candidate), findings=tuple(findings))


class Examiner:
    """Runs the detectors over one recording."""

    def __init__(
        self,
        reader: Reader,
        country: str = "generic",
        store_content_for: Sequence[str] = (),
        off: Iterable[str] = (),
        only: Iterable[str] | None = None,
        taxonomy: Taxonomy | None = None,
        step: Step = lambda name: None,
        deadline: float = float("inf"),
        *,
        plan: packs.BandPlan | None = None,
        serial: bool = False,
    ) -> None:
        self.reader = reader
        self.plan = plan if plan is not None else packs.bandplan(country)
        self.store_for = tuple(store_content_for)
        self.taxonomy = taxonomy or load()
        self.off = set(off)
        chosen = None if only is None else set(only)
        self.detectors = [
            d
            for d in detectors()
            if d.name not in self.off
            and (chosen is None or d.name in chosen)
            and not missing_programs(d)
        ]
        self.step = step
        self.deadline = deadline
        # A program using preexec_fn must not start with a helper thread alive.
        # Slice detectors finish before the pool exists.
        self.parallel = (
            not serial
            and (os.process_cpu_count() or 1) > 1
            and not any(d.needs for d in self.detectors if d.scope == "channel")
        )
        self.not_examined_windows: Counter[str] = Counter()
        self._lock = Lock()
        self.errors: set[str] = set()
        self.context = Context(
            reader.meta.centre_hz,
            reader.meta.rate_hz,
            reader.meta.seconds,
            mains_hz=50 if self.plan.country == "uk" or country == "uk" else None,
        )

    def ask(
        self, detector: Detector, subject: Channel | SliceSubject, *, parallel: bool = False
    ) -> list[Finding]:
        """Run one detector. Whatever goes wrong is recorded as an error, without its text."""
        if not parallel:
            self.step(f"detector:{detector.name}")
        found: list[Finding] = []
        active = diagnostics.current()
        began = time.monotonic() if active else 0.0
        scope = _paired_checks.get()
        paired_checks = scope[1] if scope and scope[0] is self else None
        try:
            if (
                paired_checks is not None
                and isinstance(detector, CheckedFsk)
                and isinstance(subject, Channel)
            ):
                items = detector.timed_checks(subject)
            else:
                items = ((None, item) for item in detector.examine(subject, self.context))  # ty: ignore[invalid-argument-type]
            for onset, item in items:
                verifying = time.monotonic() if active else 0.0
                kept = check(item, detector.types, detector.facts, self.store_for, self.taxonomy)
                if (
                    onset is not None
                    and paired_checks is not None
                    and isinstance(subject, Channel)
                    and kept.type == PAIRED_FSK
                    and kept.certainty == Certainty.DECODED
                    and item.content
                ):
                    paired_checks[subject.candidate.id] = onset, item.content
                found.append(Finding(detector.name, detector.version, kept))
                if active and kept.certainty == Certainty.DECODED:
                    with self._lock:
                        active.checks[kept.type] += 1
                        active.checking[kept.type] = active.checking.get(kept.type, 0) + (
                            time.monotonic() - verifying
                        )
        except ToolError as error:
            diagnostics.failure(error)
            with self._lock:
                self.errors.add(f"{detector.name}: {error}")
            found.append(Finding(detector.name, detector.version, error=str(error)))
        except Exception as error:  # noqa: BLE001 - one detector must not end the analysis
            # the text of an exception may hold part of a message, so only its kind is kept
            diagnostics.failure(error)
            with self._lock:
                self.errors.add(f"{detector.name}: {type(error).__name__}")
            found.append(Finding(detector.name, detector.version, error=type(error).__name__))
        if active:
            with self._lock:
                active.decoding[detector.name] = active.decoding.get(detector.name, 0) + (
                    time.monotonic() - began
                )
        return found

    def _channel(
        self, channel: Channel, batch_bytes: int, pool: ThreadPoolExecutor
    ) -> list[Finding]:
        wanted = [d for d in self.detectors if d.scope == "channel" and d.wants(channel.candidate)]
        if (
            not self.parallel
            or batch_bytes < PARALLEL_BATCH_BYTES
            or channel.iq.size > PARALLEL_SAMPLES
            or len(wanted) <= len(HELPER_DETECTORS)
            or not any(d.name in HELPER_DETECTORS for d in wanted)
        ):
            return [item for d in wanted for item in self.ask(d, channel)]

        # Prime the shared cached properties (active_iq includes active and envelope).
        # Only the caller uses the mutable audio and line caches.
        self.step("parallel")
        _ = channel.active_iq, channel.phase_step_hz, channel.pieces
        pending = {
            d.name: pool.submit(copy_context().run, self.ask, d, channel, parallel=True)
            for d in wanted
            if d.name in HELPER_DETECTORS
        }
        # Only the caller writes progress, and only as a detector finishes.
        # A stalled helper therefore still trips the parent's timeout.
        found: dict[str, list[Finding]] = {}
        for detector in wanted:
            if detector.name not in pending:
                found[detector.name] = self.ask(detector, channel, parallel=True)
                self.step("parallel")
        for name, future in pending.items():
            found[name] = future.result()
            self.step("parallel")
        return [item for d in wanted for item in found[d.name]]

    def _slice_checkpoint(self, detector: Detector) -> Callable[[], bool]:
        """Stop a long slice search at the deadline, reporting progress once a second."""
        reported = time.monotonic()

        def checkpoint() -> bool:
            nonlocal reported
            now = time.monotonic()
            if now >= self.deadline:
                return False
            if now - reported >= 1:
                self.step(f"detector:{detector.name}")
                reported = now
            return True

        return checkpoint

    def slice_step(
        self, survey: Survey, found: list[Candidate]
    ) -> tuple[list[Candidate], dict[int, list[Finding]]]:
        """Run the slice detectors and number the candidates they add."""
        findings: dict[int, list[Finding]] = {}
        numbered: dict[Candidate, Candidate] = {}
        found = list(found)
        for detector in self.detectors:
            if detector.scope != "slice":
                continue
            wanted = tuple(c for c in found if detector.wants(c))
            subject = SliceSubject(
                survey,
                wanted,
                self.reader,
                checkpoint=self._slice_checkpoint(detector),
                all_candidates=tuple(found),
            )
            for finding in self.ask(detector, subject):
                target = finding.evidence.candidate if finding.evidence else None
                if target is None:
                    continue
                if target.id < 0:
                    if target not in numbered:
                        numbered[target] = replace(
                            target,
                            id=len(found),
                            origin="fold" if target.origin == "fold" else "detector",
                        )
                        found.append(numbered[target])
                    target = numbered[target]
                findings.setdefault(target.id, []).append(finding)
        return found, findings

    def _covered(
        self, found: list[Candidate], findings: dict[int, list[Finding]], burst_row_s: float
    ) -> set[int]:
        """Candidates that are only a piece of a wide signal."""
        wide: list[tuple[Candidate, list[Span]]] = []
        for owner in found:
            types = {
                f.evidence.type
                for f in findings.get(owner.id, ())
                if f.evidence
                and self.taxonomy[f.evidence.type].wide
                and f.evidence.certainty >= Certainty.MEASURED
            }
            if types:
                # The survey times are coarser than a detector's sample clock, so allow
                # one survey row at either end when matching its fragments in time.
                bursts = candidates.merge_spans(
                    [Span(s.start - burst_row_s, s.stop + burst_row_s) for s in owner.spans],
                    0.0,
                )
                wide.append((owner, bursts))
        max_missed = IEEE802154_MAX_FRAME_S + 2 * burst_row_s
        inside: set[int] = set()
        for c in found:
            for w, bursts in wide:
                if c.id == w.id or c.width_hz >= 0.95 * w.width_hz:
                    continue
                overlap = min(c.high_hz, w.high_hz) - max(c.low_hz, w.low_hz)
                if (
                    overlap > 0.5 * c.width_hz
                    and c.peak_db < w.peak_db + 10
                    and overlap_s(c.spans, bursts)
                ):
                    # Search can join a gap signal and a coincident fragment in one candidate.
                    # Keep sustained unexplained activity, but allow a missed frame: long
                    # recordings are only sampled for synchronisation.
                    if any(
                        s.seconds > max_missed and s.seconds - overlap_s((s,), bursts) > max_missed
                        for s in c.spans
                    ):
                        continue
                    inside.add(c.id)
                    break
        return inside

    def _explained(
        self,
        found: list[Candidate],
        findings: dict[int, list[Finding]],
        *,
        before_channels: bool = False,
    ) -> set[int]:
        """Candidates in a range that a detector says belongs to another one."""
        ranges = [
            (c, f.evidence.covers)
            for c in found
            for f in findings.get(c.id, ())
            if f.evidence
            and f.evidence.covers
            and f.evidence.certainty >= Certainty.MEASURED
            and not (before_channels and f.evidence.type in WIDE_TONES)
        ]
        return {
            c.id
            for c in found
            for owner, (low, high) in ranges
            if c.id != owner.id
            and low <= c.centre_hz <= high
            and overlap_s(c.spans, owner.spans)
            and not self._own(findings.get(c.id, ()))
        }

    def _paired_duplicates(
        self,
        found: list[Candidate],
        findings: dict[int, list[Finding]],
        checks: Mapping[int, tuple[float, tuple[str, ...]]],
        inside: set[int],
    ) -> set[int]:
        """Keep the recovered pair rather than another view of its checked packet."""
        owners = [
            c
            for c in found
            if c.id in checks
            and c.id not in inside
            and c.origin == "detector"
            and any(
                f.detector == "srd-split"
                and f.evidence
                and f.evidence.type == PAIRED_FSK
                and f.evidence.certainty == Certainty.DECODED
                for f in findings.get(c.id, ())
            )
        ]
        if not owners:
            return set()
        duplicates = set()
        for c in found:
            if c.id not in checks or c.id in inside or c.origin not in {"steady", "burst"}:
                continue
            if self._own(
                f
                for f in findings.get(c.id, ())
                if not (
                    f.detector == CheckedFsk.name and f.evidence and f.evidence.type == PAIRED_FSK
                )
            ):
                continue
            onset, body = checks[c.id]
            for owner in owners:
                other_onset, other_body = checks[owner.id]
                # The packet detector locates onsets on a one millisecond grid.
                if body != other_body or abs(onset - other_onset) > 0.001:
                    continue
                overlap = min(c.high_hz, owner.high_hz) - max(c.low_hz, owner.low_hz)
                if (
                    overlap > 0.85 * max(c.width_hz, owner.width_hz)
                    and any(s.start <= other_onset < s.stop for s in owner.spans)
                    and overlap_s(c.spans, owner.spans) == c.on_air_s
                ):
                    duplicates.add(c.id)
                    break
        return duplicates

    def _own(self, findings: Iterable[Finding]) -> bool:
        """Whether something proved that this is a signal in its own right."""
        return any(
            f.evidence
            and f.evidence.certainty >= Certainty.MEASURED
            and self.taxonomy[f.evidence.type].kind == "signal"
            for f in findings
        )

    def _order(self, found: list[Candidate], findings: dict[int, list[Finding]]) -> list[Candidate]:
        """Strongest first, every fourth place to the weakest or shortest, known interference last."""

        def known(c: Candidate) -> bool:
            return any(
                f.evidence
                and f.evidence.certainty >= Certainty.MEASURED
                and self.taxonomy[f.evidence.type].kind != "signal"
                for f in findings.get(c.id, ())
            )

        strong = sorted((c for c in found if not known(c)), key=lambda c: -c.snr_db)
        out: list[Candidate] = []
        while strong:
            take_weak = len(out) % 4 == 3
            pick = min(strong, key=lambda c: (c.on_air_s, c.snr_db)) if take_weak else strong[0]
            strong.remove(pick)
            out.append(pick)
        return out + sorted((c for c in found if known(c)), key=lambda c: -c.snr_db)

    def run(self) -> Analysis:
        # Channels run in sequence, including the helper finishing each one.
        # Discard the distinct packet set even on an interrupted examination.
        self.not_examined_windows.clear()
        meta = self.reader.meta
        dropped = known_loss(meta)
        cuts = sorted({at for at, _ in meta.gaps if 0 < at < meta.samples})
        if cuts:
            result = self._sections(cuts, dropped)
        else:
            original = self.context
            self.context = replace(original, packet_trials=PacketTrials())
            try:
                result = self._run()
            finally:
                self.context = original
        if result.clip > CLIPPED:
            result = replace(
                result,
                observations=tuple(
                    replace(o, possible_overload=True) if o.named.type != "overload" else o
                    for o in result.observations
                ),
            )
        return replace(result, dropped=dropped, gaps=meta.gaps)

    def _sections(self, cuts: list[int], dropped: int | None) -> Analysis:
        """Survey the whole capture for levels, but decode each continuous run alone."""
        began = time.monotonic()
        meta = self.reader.meta
        self.step("survey")
        whole = make_survey(self.reader, burst_map=False, step=self.step)
        minimum = survey.minimum_samples(meta.rate_hz)
        rows: list[Observed] = []
        skipped = 0
        sections = list(zip([0, *cuts], [*cuts, meta.samples], strict=True))
        # Keep the extra Inmarsat-C search budget once per recording, not once per gap.
        longest_start, _ = max(sections, key=lambda interval: interval[1] - interval[0])
        for first, stop in sections:
            if stop - first < minimum or time.monotonic() > self.deadline:
                skipped += 1
                continue
            # Keep diagnostics, settings and the deadline. The reader, detector
            # context, survey and channel bank never span a loss marker.
            part = copy(self)
            part.reader = self.reader.section(first, stop, dropped=dropped)
            part.context = replace(
                self.context, seconds=part.reader.meta.seconds, packet_trials=PacketTrials()
            )
            result = part._run(recover_inmarsat=first == longest_start)
            share = (stop - first) / meta.samples
            for row in result.observations:
                if row.named.type != "overload":
                    rows.append(_on_clock(row, len(rows), first / meta.rate_hz, share))
        # The overload observation describes the capture, not each short run.
        if whole.clip > CLIPPED:
            for detector in self.detectors:
                if isinstance(detector, Artefacts):
                    for finding in self.ask(detector, SliceSubject(whole, (), self.reader)):
                        if finding.evidence and (target := finding.evidence.candidate):
                            candidate = replace(target, id=len(rows), origin="detector")
                            named = from_findings(
                                candidate, None, (finding,), self.plan, self.taxonomy
                            )
                            rows.append(Observed(candidate, named, None, (finding,), True))
        return Analysis(
            code_version=__version__,
            survey_version=survey.VERSION,
            took_s=time.monotonic() - began,
            floor_db=float(whole.floor_db[whole.usable].mean()),
            clip=whole.clip,
            not_examined=sum(not o.examined and not o.inside for o in rows),
            turned_off=tuple(sorted(self.off)),
            observations=tuple(rows),
            errors=tuple(sorted(self.errors)),
            skipped_runs=skipped,
        )

    def _run(self, *, recover_inmarsat: bool = True) -> Analysis:
        began = time.monotonic()
        self.step("survey")
        with diagnostics.phase("transform"):
            made = make_survey(self.reader, step=self.step)
        self.step("candidates")
        with diagnostics.phase("gate"):
            found = candidates.find(made)
        if active := diagnostics.current():
            active.job.phase("decode")
        found, findings = self.slice_step(made, found)
        inside = self._covered(found, findings, made.burst_row_s) | self._explained(
            found, findings, before_channels=True
        )
        sidebands = {
            index: level
            for rows in findings.values()
            for row in rows
            if isinstance(row.evidence, Inventory)
            for index, level in row.evidence.sidebands.items()
        }
        # Matched sidebands still get channel checks, so a stronger independent
        # signal can prove itself before the reader sideband is hidden.
        protected = {index for index, rows in findings.items() if self._own(rows)} | set(sidebands)
        inside |= candidates.companions(
            [c for c in found if c.id not in inside], made.burst_row_s, protected=protected
        )
        self.context = replace(self.context, subchannel_seconds=made.seconds)
        neighbours: dict[int, list[Finding]] = {}
        measured: dict[int, Measurements] = {}
        examined: set[int] = set()
        narrow = [c for c in found if c.id not in inside and not c.teeth]
        wide = [c for c in narrow if c.width_hz > WIDEST_HZ]
        narrow = self._order([c for c in narrow if c.width_hz <= WIDEST_HZ], findings)
        for c in wide:
            self.step("measure")
            measured[c.id] = self._measure_wide(made, c)
            examined.add(c.id)
        bank = Channeliser(self.reader, made)
        # Keep private checked words in this run without changing the detector dispatch contract.
        paired_checks: _PairedChecks = {}
        self.step("channels")
        with _paired_checks.set((self, paired_checks)), ThreadPoolExecutor(max_workers=1) as pool:
            for channel in bank.run(narrow):
                c = channel.candidate
                for row in self._channel(channel, bank.batch_bytes, pool):
                    if row.detector == "fourfsk" and row.evidence and row.evidence.candidate:
                        neighbours.setdefault(c.id, []).append(row)
                    else:
                        findings.setdefault(c.id, []).append(row)
                self.step("measure")
                measured[c.id] = channel.measurements
                # Count actual refusals after the helper has joined. Keep
                # positive evidence from the other readers on this channel.
                trials = self.context.packet_trials
                missed = trials.below_rate[c.id] if trials is not None else 0
                if missed:
                    self.not_examined_windows[LENGTH_FORMAT] += missed
                if (
                    missed
                    and c.id not in neighbours
                    and not any(f.evidence for f in findings.get(c.id, ()))
                ):
                    diagnostics.log("skip", "SampleRateError")
                else:
                    examined.add(c.id)
                if time.monotonic() > self.deadline:
                    diagnostics.log("skip", "TimeLimit")
                    break
                self.step("channels")
        made.bursts = None
        trials = self.context.packet_trials
        meta = self.reader.meta
        if (
            trials is not None
            and not meta.gaps
            and not meta.dropped
            and not self.errors
            and all(c.id in examined for c in narrow)
        ):
            # A late failure on another channel can overturn an early match.
            # No cut, including a live first cut, makes this decision itself.
            verifying = time.monotonic() if active else 0.0
            confirmed = trials.confirmed_channels()
            for channel_id in confirmed:
                rows = findings[channel_id]
                for index, row in enumerate(rows):
                    item = row.evidence
                    if row.detector == BurstFormats.name and item and item.type == LENGTH_FORMAT:
                        rows[index] = replace(
                            row, evidence=replace(item, certainty=Certainty.DECODED)
                        )
            if active and confirmed:
                active.checks[LENGTH_FORMAT] += len(confirmed)
                active.checking[LENGTH_FORMAT] = active.checking.get(LENGTH_FORMAT, 0) + (
                    time.monotonic() - verifying
                )
        inside |= self._explained(found, findings)
        inside |= self._paired_duplicates(found, findings, paired_checks, inside)
        # A matched mirror of the reader modulation is a piece of the reader,
        # unless channel checks or another detector proved it is its own signal.
        inside |= {
            c.id for c in found if c.id in sidebands and not self._own(findings.get(c.id, ()))
        }
        self.step("naming")
        observations = []
        combs = [c for c in found if c.teeth]
        for c in found:
            own = tuple(findings.get(c.id, ()))
            named = from_findings(c, measured.get(c.id), own, self.plan, self.taxonomy)
            # A single FSK tone or a mirrored reader sideband can look keyed.
            # Keep the findings. Only a close mirror explains repeated words.
            if (
                c.id in inside
                and named.type
                and named.certainty == Certainty.LIKELY
                and self.taxonomy[named.type].general
            ) or (
                named.type == "ook-device"
                and named.certainty <= sidebands.get(c.id, Certainty.UNKNOWN)
            ):
                named = Named(None, Certainty.UNKNOWN)
            if named.type and not c.teeth and self._is_tooth(c, named.type, combs):
                continue
            if not c.teeth and named.certainty < Certainty.DECODED and self._is_hop(own):
                continue
            done = c.id in examined or bool(c.teeth)
            observations.append(
                Observed(c, named, measured.get(c.id), own, done, inside=c.id in inside)
            )
        if neighbours:
            observations = _split_voice(observations, neighbours, self.plan, self.taxonomy)
        if recover_inmarsat:
            self._recover_inmarsat(made, observations)
        return Analysis(
            code_version=__version__,
            survey_version=survey.VERSION,
            took_s=time.monotonic() - began,
            floor_db=float(made.floor_db[made.usable].mean()),
            clip=made.clip,
            not_examined=sum(not o.examined and not o.inside for o in observations),
            turned_off=tuple(sorted(self.off)),
            observations=tuple(observations),
            errors=tuple(sorted(self.errors)),
        )

    def _recover_inmarsat(self, made: Survey, observations: list[Observed]) -> None:
        """Add independently measured carriers without changing the other readers' inputs."""
        if time.monotonic() > self.deadline:
            return
        detector = next((d for d in self.detectors if d.name == "inmarsat-c"), None)
        if detector is None:
            return
        known = tuple(
            o.candidate for o in observations if o.named.type == detector.name and not o.inside
        )
        reported = time.monotonic()

        def checkpoint() -> bool:
            nonlocal reported
            now = time.monotonic()
            if now >= self.deadline:
                return False
            if now - reported >= 1:
                self.step(f"detector:{detector.name}")
                reported = now
            return True

        subject = SliceSubject(made, known, self.reader, checkpoint=checkpoint)
        number = max((o.candidate.id for o in observations), default=-1) + 1
        for finding in self.ask(detector, subject):
            item = finding.evidence
            if item is None or item.candidate is None:
                continue
            candidate = replace(item.candidate, id=number)
            own = (replace(finding, evidence=replace(item, candidate=candidate)),)
            named = from_findings(candidate, None, own, self.plan, self.taxonomy)
            observations.append(Observed(candidate, named, None, own, True))
            number += 1

    def _is_tooth(self, c: Candidate, type_id: str, combs: list[Candidate]) -> bool:
        if self.taxonomy[type_id].kind != "interference":
            return False
        return any(any(c.low_hz <= tooth <= c.high_hz for tooth in comb.teeth) for comb in combs)

    def _is_hop(self, own: Sequence[Finding]) -> bool:
        """Whether this is one channel of a hopping signal, which is listed as a whole."""
        return any(f.evidence and f.evidence.type == "hopping" for f in own)

    def _measure_wide(self, made: Survey, c: Candidate) -> Measurements:
        """A wide candidate gets a simpler description, from half a second of full-rate samples."""
        start = max(0.0, min(c.spans[0].start, made.seconds - 0.5)) if c.spans else 0.0
        subject = SliceSubject(made, (c,), self.reader)
        rate = made.rate_hz
        width = min(c.width_hz * 1.1, rate)
        iq = subject.tune(c.centre_hz, width, start, 0.5, rate)
        density = made.noise_density(c.low_hz, c.high_hz)
        whole = (Span(start, start + iq.size / rate),)
        return measure(Channel(c, rate, iq, whole, density * width, noise_density=density))


def _split_voice(
    rows: list[Observed],
    neighbours: dict[int, list[Finding]],
    plan: packs.BandPlan,
    taxonomy: Taxonomy,
) -> list[Observed]:
    """Keep independent names and prefer an existing narrow observation of the same signal."""
    result: list[Observed] = []
    number = max((row.candidate.id for row in rows), default=-1) + 1
    for row in rows:
        matches = neighbours.get(row.candidate.id)
        if not matches or row.named.type not in (None, "nfm-voice"):
            result.append(row)
            continue
        for finding in matches:
            item = finding.evidence
            assert item and item.candidate
            cell = item.candidate
            if any(
                other.named.type == item.type
                and abs(other.candidate.centre_hz - cell.centre_hz) < 6250
                and overlap_s(other.candidate.spans, cell.spans)
                for other in (*rows, *result)
            ):
                continue
            target = replace(cell, id=number)
            number += 1
            own = (replace(finding, evidence=replace(item, candidate=target)),)
            named = from_findings(target, None, own, plan, taxonomy)
            result.append(Observed(target, named, None, own, True))
    return result
