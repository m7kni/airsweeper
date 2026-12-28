"""Measure IEEE 802.15.4-2006 2450 MHz O-QPSK synchronisation only.

Clauses 6.1, 6.3 and 6.5: 5 MHz raster, 2 Mchip/s, eight zero symbols
then delimiter 0xA7, low nibble first. No inference about higher layers.
"""

from collections.abc import Iterator, Mapping
from typing import Literal

import numpy as np
from numpy.typing import NDArray

from airsweeper.detectors.base import Context, SliceSubject
from airsweeper.model import Candidate, Certainty, Evidence, Fact, Span

RATE = 4_000_000
WIDTH = 2_000_000
HEADER = 10 * 32 * 2


def _turns(word: int) -> NDArray[np.float32]:
    # Sample half-sines at their peaks: I,Q,I,Q,... . The signed quarter
    # turns between peaks remove the unknown phase of the receiver.
    signs = np.array([1 if bit == "1" else -1 for bit in f"{word:032b}"], np.float32)
    turns = signs[1:] * signs[:-1]
    turns[1::2] *= -1
    return turns


# Table 24 in transmission order, c0 first.
ZERO, SEVEN, TEN = map(_turns, (0xD9C3522E, 0x9C3522ED, 0x7B8C9607))


def _find(iq: NDArray[np.complex64]) -> int | None:
    """Find a full synchronisation header, trying both sample phases."""
    for phase in range(2):
        x = iq[phase::2]
        if len(x) < HEADER // 2:
            continue
        turns = (x[1:] * x[:-1].conj()).imag
        # Normalise each symbol separately so a single spike cannot stand
        # in for a preamble. The energy bounds the sum of adjacent products.
        energy = np.correlate(abs(x) ** 2, np.ones(32, np.float32))
        score = np.correlate(turns, ZERO) / np.maximum(energy, 1e-25)
        # Eight successive near-matches. Do not depend on a burst edge.
        size = len(x) - HEADER // 2 + 1
        starts = np.flatnonzero(score[:size] > 0.45)
        for offset in range(32, 256, 32):
            starts = starts[score[starts + offset] > 0.45]
        if not starts.size:
            continue
        # Both distinct delimiter symbols must follow at exactly this clock.
        for offset, code in ((256, SEVEN), (288, TEN)):
            indices = starts + offset
            values = turns[indices[:, None] + np.arange(31)]
            starts = starts[(values @ code) > 0.55 * energy[indices]]
        if starts.size:
            return phase + 2 * int(starts[0])
    return None


class IEEE802154:
    name = "ieee802154"
    version = 1
    scope: Literal["slice"] = "slice"
    types = ("ieee802154",)
    needs: tuple[str, ...] = ()
    facts: Mapping[str, Fact] = {"channel": Fact(low=11, high=26)}

    def wants(self, candidate: Candidate) -> bool:
        return False  # a short burst need not have a search candidate

    def examine(self, subject: SliceSubject, context: Context) -> Iterator[Evidence]:
        survey = subject.survey
        for number in range(11, 27):
            hz = 2_405_000_000 + (number - 11) * 5_000_000
            # Allow up to 50 kHz of the outer skirt outside the flat passband.
            if abs(hz - survey.centre_hz) + WIDTH // 2 - 50_000 > survey.usable_hz / 2:
                continue
            low, high = hz - WIDTH // 2, hz + WIDTH // 2
            # Sample about a second per channel on long slices. On shorter
            # ones overlap by a header so we do not split a lone preamble.
            length = min(0.1 + HEADER / RATE, survey.seconds)
            count = min(10, int(np.ceil(survey.seconds / 0.1)))
            for start in np.linspace(0, survey.seconds - length, count).tolist():
                iq = subject.tune(hz, WIDTH, start, length, RATE)
                at = _find(iq)
                if at is None:
                    continue
                power = float(np.mean(abs(iq[at : at + HEADER]) ** 2))
                noise = survey.noise_density(low, high) * WIDTH
                span = Span(start + at / RATE, min(survey.seconds, start + (at + HEADER) / RATE))
                candidate = Candidate(
                    -1,
                    low,
                    high,
                    hz,
                    10 * float(np.log10(max(power / max(noise, 1e-25) - 1, 1e-3))),
                    float(survey.max_db[survey.index(low) : survey.index(high) + 1].max()),
                    span.seconds / survey.seconds,
                    (span,),
                    origin="detector",
                )
                yield Evidence(
                    self.types[0], Certainty.MEASURED, 0.9, {"channel": number}, candidate
                )
                break


DETECTORS = (IEEE802154(),)
