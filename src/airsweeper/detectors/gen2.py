"""GS1 EPC Gen2 v2.1 reader measurements (Figure 6-4, Table 6-32 and Annex F)."""

from collections.abc import Iterator, Mapping
from typing import ClassVar, Literal

import numpy as np
from numpy.typing import NDArray
from scipy.ndimage import binary_closing, binary_opening, maximum_filter1d, uniform_filter1d

from airsweeper import gen2
from airsweeper.candidates import merge_spans
from airsweeper.detectors.base import Context, Inventory, SliceSubject
from airsweeper.model import Candidate, Certainty, Evidence, Fact, Span, overlap_s, score_count

_RATE = 2_000_000
_PASSBAND_HZ = 650_000
_MIN_QUERIES = 2
# Figure 6-4 and Table 6-32 bound a Query to under 1.5 ms, even at 25 us Tari.
_SEPARATION_S = 0.0015


def _sliced_envelope(iq: NDArray[np.complex64]) -> NDArray[np.float32]:
    """Use the local CW level, not the highest noisy sample, to slice the envelope."""
    envelope = uniform_filter1d(np.abs(iq), 3)
    cw = maximum_filter1d(uniform_filter1d(envelope, 32), 256)
    pair = np.ones(2, bool)
    high = binary_opening(envelope > 0.52 * cw, structure=pair)
    return binary_closing(high, structure=pair).astype(np.float32)


def _calibrated(iq: NDArray[np.complex64], start: int) -> tuple[float, float] | None:
    """Confirm three calibration intervals and pulse widths; return Tari and carrier offset."""
    # Re-measure around the checked preamble with a local, robust high level rather
    # than the peak envelope used by the offline reader to find potential frames.
    lead = 32
    if start < lead:
        return None
    local = iq[start - lead : start + 700]
    envelope = uniform_filter1d(np.abs(local), 2)
    edges = np.diff((envelope > 0.5 * np.percentile(envelope, 80)).astype(np.int8))
    falls = np.flatnonzero(edges == -1) + 1
    first = int(np.searchsorted(falls, lead - 3))
    if first + 4 > falls.size or falls[first] > lead + 3:
        return None
    falls = falls[first : first + 4]
    rises = np.flatnonzero(edges == 1) + 1
    rises = rises[np.searchsorted(rises, falls[0]) :][:4]
    if rises.size != 4 or np.any(rises[:3] >= falls[1:]):
        return None
    delimiter, *widths = (rises - falls) / 2
    tari, rtcal, trcal = np.diff(rises) / 2
    # Allow for sample quantisation, channel filtering and noise, not extra symbols.
    if not (
        11.875 - 1.0 <= delimiter <= 13.125 + 1.0
        and 6.25 - 0.75 <= tari <= 25.0 + 0.75
        and 2.5 * tari - 1.5 <= rtcal <= 3.0 * tari + 1.5
        and 1.1 * rtcal - 1.5 <= trcal <= 3.0 * rtcal + 1.5
        and min(widths) >= max(2.0, 0.265 * tari) - 1.0
        and max(widths) <= 0.525 * tari + 1.0
    ):
        return None
    # Use the carrier just before the delimiter to avoid giving a nearby candidate
    # the name merely because its widened cut can hear the same Query.
    cw = local[: falls[0] - 3]
    offset = float(np.angle(np.vdot(cw[:-3], cw[3:])) * (_RATE / (6 * np.pi)))
    return float(tari), offset


def _noise_variance(survey: object, candidate: Candidate) -> float:
    """Per-sample noise power after tuning to the slice rate, or zero when unavailable."""
    density = getattr(survey, "noise_density", None)
    if not callable(density):
        return 0.0
    try:
        value = density(candidate.low_hz, candidate.high_hz)
    except TypeError, ValueError:
        return 0.0
    if not isinstance(value, (int, float)) or value <= 0:
        return 0.0
    return float(value) * _RATE


def _sidebands(subject: SliceSubject, reader: Candidate, carrier: float) -> dict[int, Certainty]:
    """Find copies of the reader modulation on opposite sides of its carrier."""
    survey = subject.survey
    # Neither side may wrap at the recording edge or include the reference.
    limit = min(0.48 * _RATE, survey.rate_hz / 2 - abs(carrier - survey.centre_hz))
    windows: dict[float, list[Candidate]] = {}
    for c in subject.all_candidates:
        if c.id == reader.id or not c.spans or c.on_air_s <= 0:
            continue
        # A candidate on the carrier is another view of the reader itself.
        if c.low_hz <= carrier <= c.high_hz:
            continue
        if max(abs(c.high_hz - carrier), abs(c.low_hz - carrier)) >= limit:
            continue
        shared = overlap_s(c.spans, reader.spans)
        if shared < 0.9 * c.on_air_s:
            continue
        for start in _windows(c, reader, shared):
            windows.setdefault(start, []).append(c)

    # Share the tuned cut and FFT across simultaneous candidates. A mismatch
    # in any sampled window leaves the candidate free to keep its own name.
    matched: dict[int, Certainty] = {}
    for start, candidates in windows.items():
        iq = subject.tune(carrier, _RATE, start, 0.08, _RATE)
        noise = {c.id: _noise_variance(survey, c) for c in candidates}
        hits = _mirrors(iq, carrier, candidates, noise)
        for c in candidates:
            matched[c.id] = min(
                matched.get(c.id, Certainty.MEASURED), hits.get(c.id, Certainty.UNKNOWN)
            )
    return {index: level for index, level in matched.items() if level}


def _windows(candidate: Candidate, reader: Candidate, shared: float) -> set[float]:
    """Sample early, middle and late in shared airtime, skipping silent gaps."""
    starts = set()
    targets = [shared * fraction for fraction in (0.9, 0.5, 0.1)]
    elapsed = 0.0
    i = 0
    for span in candidate.spans:
        while i < len(reader.spans) and reader.spans[i].start < span.stop:
            active = reader.spans[i]
            begin = max(active.start, span.start)
            duration = max(0.0, min(active.stop, span.stop) - begin)
            while targets and targets[-1] < elapsed + duration:
                at = begin + targets.pop() - elapsed
                # Align nearby probes while keeping the active instant inside.
                starts.add(max(0, round(at / 0.04) - 1) * 0.04)
            if not targets:
                return starts
            elapsed += duration
            if active.stop > span.stop:
                break
            i += 1
    return starts


def _mirrors(
    iq: NDArray[np.complex64],
    carrier: float,
    candidates: list[Candidate],
    noise_power: Mapping[int, float] | None = None,
) -> dict[int, Certainty]:
    # Remove the slowly changing carrier phase. Real amplitude modulation
    # then has conjugate sidebands, including the phase of each pulse edge.
    cw = uniform_filter1d(iq, 128)
    max_abs = max(1e-12, 0.1 * float(abs(cw).max()))
    denom = np.maximum(abs(cw), max_abs)
    multiplier = abs(cw) / denom
    iq *= cw.conj() / denom
    size = 1024
    blocks = iq[: iq.size // size * size].reshape(-1, size)
    if len(blocks) < 16:
        return {}
    window = np.hanning(size).astype(np.float32)
    spectrum = np.fft.fft(blocks * window)
    hz = np.fft.fftfreq(size, 1 / _RATE)
    # Compare the timing of the outer marks with the close-in reader pulses.
    reference = np.linalg.norm(spectrum[:, (abs(hz) > 20_000) & (abs(hz) < 80_000)], axis=1)
    scaled = multiplier[: len(blocks) * size].reshape(-1, size)
    noise_weight = float(np.sum((window[None, :] ** 2) * (scaled**2)))
    matched: dict[int, Certainty] = {}
    for candidate in candidates:
        bins = np.flatnonzero(
            (candidate.low_hz <= carrier + hz) & (carrier + hz <= candidate.high_hz)
        )
        if not bins.size:
            # A candidate narrower than one FFT bin still belongs to the bin at its centre.
            step = _RATE / size
            bins = np.array([round((candidate.centre_hz - carrier) / step) % size])
        side, mirror = spectrum[:, bins], spectrum[:, -bins].conj()
        power = np.vdot(side, side).real + np.vdot(mirror, mirror).real
        # Normalise by both powers so an unrelated strong tone on
        # either side counts against a match even if its timing agrees.
        if power <= 0:
            continue
        cross = np.vdot(side, mirror).real
        raw = 2 * cross / power
        symmetry = raw
        variance = 0.0 if noise_power is None else noise_power.get(candidate.id, 0.0)
        if variance > 0:
            signal_power = power / 2 - len(bins) * variance * noise_weight
            if signal_power > 0:
                symmetry = min(1.0, cross / signal_power)
        # Correcting for noise can inflate a noise-only match, so keep a raw floor.
        if symmetry < 0.5 or raw < 0.15:
            continue
        marks = np.linalg.norm(side, axis=1)
        if not marks.std() or not reference.std():
            continue
        timing = np.corrcoef(marks, reference)[0, 1]
        # Repeated inventories can even repeat a whole apparent word.
        # Require closer agreement to explain a measured repetition.
        if symmetry > 0.9 and timing > 0.98:
            matched[candidate.id] = Certainty.MEASURED
        elif timing > 0.6:
            matched[candidate.id] = Certainty.LIKELY
    return matched


class Gen2:
    name = "rfid-gen2"
    version = 4
    scope: Literal["slice"] = "slice"
    types = ("rfid-uhf",)
    needs: tuple[str, ...] = ()
    facts: ClassVar = {"queries": Fact("", _MIN_QUERIES), "tari_us": Fact("µs", 5.5, 25.75)}

    def wants(self, candidate: Candidate) -> bool:
        return (
            not candidate.teeth
            and candidate.width_hz <= 500_000
            and candidate.longest_s >= _SEPARATION_S
            and candidate.snr_db >= 6.0
        )

    def examine(self, subject: SliceSubject, context: Context) -> Iterator[Evidence]:
        if context.rate_hz < _RATE:
            return
        # The candidate can be mostly CW. The ordinary channel cut may throw away
        # the modulation sidebands. Read bounded stretches from the original slice.
        named_carriers: list[float] = []
        slack = max(4_000, 2 * subject.survey.bin_hz)
        for candidate in sorted(subject.candidates, key=lambda c: -c.snr_db)[:12]:
            hits: list[tuple[float, float]] = []
            windows = merge_spans(
                [
                    Span(max(0.0, span.start - _SEPARATION_S), span.stop + _SEPARATION_S)
                    for span in candidate.spans
                ],
                0.0,
            )
            for window in sorted(windows, key=lambda span: -span.seconds)[:4]:
                iq = subject.tune(
                    candidate.centre_hz,
                    _PASSBAND_HZ,
                    window.start,
                    min(0.12, window.seconds),
                    _RATE,
                )
                previous = -round(_RATE * _SEPARATION_S)
                for at, _ in gen2.queries(_sliced_envelope(iq), _RATE):
                    if at - previous < _RATE * _SEPARATION_S:
                        continue
                    if (checked := _calibrated(iq, at)) is None:
                        continue
                    tari, offset = checked
                    carrier = candidate.centre_hz + offset
                    if candidate.low_hz - slack <= carrier <= candidate.high_hz + slack:
                        hits.append((carrier, tari))
                        previous = at
                if len(hits) >= _MIN_QUERIES:
                    carrier, _ = np.median(hits, axis=0)
                    matched = [tari for hz, tari in hits if abs(hz - carrier) <= slack]
                    if len(matched) < _MIN_QUERIES:
                        continue
                    if all(abs(hz - carrier) > slack for hz in named_carriers):
                        named_carriers.append(float(carrier))
                        yield Inventory(
                            "rfid-uhf",
                            Certainty.MEASURED,
                            score_count(len(matched), _MIN_QUERIES),
                            {"queries": len(matched), "tari_us": float(np.median(matched))},
                            candidate,
                            covers=(
                                round(candidate.low_hz - slack),
                                round(candidate.high_hz + slack),
                            ),
                            sidebands=_sidebands(subject, candidate, float(carrier)),
                        )
                    break


DETECTORS = (Gen2(),)
