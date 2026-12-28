"""Measure brief FM pulses with a 32 kHz alternating lead.

The timing windows are empirical. No standard, sync word or payload check is known.
A 32 kHz line fits alternating symbols at 64 kbaud but does not prove that rate.
Report the first qualifying pulse, then the start spacing and duration of the
next qualifying pulse in the same continuous cut, if present. This is not a
repetition period. The smoothed power edges can widen a pulse by about 24 us.
The extra time in an extended pulse has no inferred meaning. Without sustained
alternation, leave generic burst timing to the channel measurements.

Synthetic checks through examine: 0/160 independent noise cuts and 0/160
independently generated pulse pairs with randomised phase passed. Each cut
lasted 8 ms at 512 ksample/s. These are not field false-positive rates.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from typing import Literal

import numpy as np
from scipy.ndimage import uniform_filter1d

from airsweeper.channel import Channel
from airsweeper.detectors.base import Context
from airsweeper.model import Candidate, Certainty, Evidence, Fact, FactValue


class Alternation:
    name = "alternation"
    version = 2
    scope: Literal["channel"] = "channel"
    types = ("alternating-pulse",)
    needs = ()
    facts: Mapping[str, Fact] = {
        "duration": Fact("s", 0.00045, 0.00118),
        "form": Fact(words=frozenset({"short", "extended"})),
        "spacing": Fact("s", 0.00045),
        "next_duration": Fact("s", 0.00045, 0.00118),
        "alternation": Fact("Hz", 32000, 32000),
        "line": Fact("Hz", 10000, 30000),
    }

    def wants(self, candidate: Candidate) -> bool:
        return 45000 <= candidate.width_hz <= 200000

    def examine(self, subject: Channel, context: Context) -> Iterator[Evidence]:
        rate = subject.rate_hz
        if rate < 200000:
            return
        # Exclude the ramp and the end of the shorter pulse. Both forms
        # have at least twelve complete cycles in this interval.
        n = round(rate * 0.000375)
        reference = np.exp(-2j * np.pi * 32000 * np.arange(n) / rate)
        for piece in subject.pieces:
            x = subject.iq[piece]
            if x.size < rate * 0.00045:
                continue
            power = uniform_filter1d(abs(x) ** 2, round(rate * 0.000024))
            on = power > 3 * np.median(power)
            edges = np.flatnonzero(np.diff(np.r_[False, on, False])).reshape(-1, 2)
            facts: dict[str, FactValue] = {}
            first = 0
            for start, end in edges:
                duration = float(end - start) / rate
                if start == 0 or end == x.size:
                    continue
                if not (0.00045 <= duration <= 0.00059 or 0.00099 <= duration <= 0.00118):
                    continue
                at = start + round(rate * 0.00006)
                y = x[at : at + n + 1]
                hz = np.angle(y[1:] * y[:-1].conj()) * (rate / (2 * np.pi))
                projection = hz * reference
                tone = projection.mean()
                line = float(abs(tone))
                if abs(hz.mean()) > 10000 or not 10000 <= line <= 30000:
                    continue
                if line < 0.4 * hz.std():
                    continue
                # A gap in the middle can leave a strong line overall. Each
                # four-cycle block must supply at least half the mean amplitude
                # in phase with the common tone. Keep one phase origin throughout.
                if any(
                    (block.mean() * tone.conjugate()).real < 0.5 * line**2
                    for block in np.array_split(projection, 3)
                ):
                    continue
                if facts:
                    facts["spacing"] = float(start - first) / rate
                    facts["next_duration"] = duration
                    break
                first = int(start)
                facts = {
                    "duration": duration,
                    "form": "short" if duration <= 0.00059 else "extended",
                    "alternation": 32000,
                    "line": round(line),
                }
            if facts:
                yield Evidence("alternating-pulse", Certainty.MEASURED, 0.8, facts)
                return


DETECTORS = (Alternation(),)
