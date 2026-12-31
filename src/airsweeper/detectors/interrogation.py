"""Legacy secondary-surveillance interrogation timing only (ICAO Annex 10 IV).

The offline timing reader measures the three clear Mode A/C pulses. It requires
three matching triplets and a gap after P3. This excludes isolated matches and
nearby pulses belonging to a longer format. No replies or addresses are read.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Literal

import numpy as np
from numpy.typing import NDArray
from scipy.ndimage import uniform_filter1d

from airsweeper.detectors.base import Context, SliceSubject
from airsweeper.model import Candidate, Certainty, Evidence, Fact, Span, score_count

HZ = 1_030_000_000
RATE = 5_000_000
WIDTH = 4_000_000
_NEED = 3


def timings(iq: NDArray[np.complex64], rate_hz: int) -> dict[int, NDArray[np.float64]]:
    """Return P1 times in seconds by confirmed P1 to P3 spacing in microseconds."""
    if rate_hz < RATE or iq.size < 32:
        return {}
    per_us = rate_hz / 1_000_000
    envelope = uniform_filter1d(np.abs(iq).astype(np.float64), max(1, round(per_us * 0.3)))
    high = envelope > 4 * np.median(envelope)
    edges = np.diff(high.astype(np.int8), prepend=0, append=0)
    rise = np.flatnonzero(edges == 1)
    fall = np.flatnonzero(edges == -1)
    width = (fall - rise) / per_us
    full = (rise > 0) & (fall < iq.size) & (width >= 0.5) & (width <= 1.1)
    times = rise / per_us
    p1_p2 = times[1:-1] - times[:-2]
    p1_p3 = times[2:] - times[:-2]
    after_p3 = np.diff(np.append(times[2:], iq.size / per_us))
    triplet = full[:-2] & full[1:-1] & full[2:] & (abs(p1_p2 - 2) <= 0.21) & (after_p3 > 3)
    result = {}
    for spacing in (8, 21):
        found = rise[:-2][triplet & (abs(p1_p3 - spacing) <= 0.21)]
        if found.size >= _NEED:
            result[spacing] = found / rate_hz
    return result


class LegacyInterrogation:
    """Find the short pulse triplets even when a whole-slice average hides them."""

    name = "legacy-interrogation"
    version = 1
    scope: Literal["slice"] = "slice"
    types = ("legacy-interrogation",)
    needs: tuple[str, ...] = ()
    facts: Mapping[str, Fact] = {
        "mode_a_triplets": Fact(low=0, high=100_000),
        "mode_c_triplets": Fact(low=0, high=100_000),
    }

    def wants(self, candidate: Candidate) -> bool:
        return False  # interrogations are found directly in the slice

    def examine(self, subject: SliceSubject, context: Context) -> Iterable[Evidence]:
        survey = subject.survey
        if survey.rate_hz < RATE or abs(survey.centre_hz - HZ) + WIDTH / 2 > survey.usable_hz / 2:
            return
        window = min(survey.seconds, 0.125)
        if window <= 0:
            return
        windows = min(4, int(survey.seconds / window))
        for start in np.linspace(0.0, survey.seconds - window, windows).tolist():
            iq = subject.tune(HZ, WIDTH, start, window, RATE)
            hits = timings(iq, RATE)
            if not hits:
                continue
            count = sum(times.size for times in hits.values())
            spans = tuple(
                sorted(
                    (
                        Span(start + float(t), start + float(t) + (spacing + 0.8) * 1e-6)
                        for spacing, times in hits.items()
                        for t in times
                    ),
                    key=lambda s: s.start,
                )
            )
            low, high = HZ - WIDTH // 2, HZ + WIDTH // 2
            bins = slice(survey.index(low), survey.index(high) + 1)
            peak = float(survey.max_db[bins].max())
            snr = float((survey.max_db[bins] - survey.floor_db[bins]).max())
            candidate = Candidate(
                -1,
                low,
                high,
                HZ,
                snr,
                peak,
                sum(s.seconds for s in spans) / window,
                spans,
                origin="detector",
            )
            yield Evidence(
                self.name,
                Certainty.MEASURED,
                score_count(count, _NEED),
                {"mode_a_triplets": len(hits.get(8, ())), "mode_c_triplets": len(hits.get(21, ()))},
                candidate,
            )
            return


DETECTORS = (LegacyInterrogation(),)
