"""A narrow carrier and weak AM locked to the recording clock.

The offsets and ripple period are empirical, not a radio standard. A carrier
alone at one of these offsets could equally be a station on a channel grid.
Even with the ripple, the source is only a suspected receiver artefact.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from typing import Literal

import numpy as np

from airsweeper.channel import Channel
from airsweeper.detectors.base import Context
from airsweeper.model import Candidate, Certainty, Evidence, Fact

RIPPLE_SAMPLES = 2048


class SampleClock:
    name = "sample-clock"
    version = 1
    scope: Literal["channel"] = "channel"
    types = ("sample-clock-line",)
    needs: tuple[str, ...] = ()
    facts: Mapping[str, Fact] = {
        "ripple": Fact("Hz", 0, 25_000),
        "carrier_fraction": Fact("", 0, 1),
    }

    def wants(self, candidate: Candidate) -> bool:
        return candidate.width_hz <= 25_000 and candidate.longest_s >= 1 and candidate.duty > 0.9

    @staticmethod
    def grid_error(offset: float, rate_hz: int, width_hz: int) -> float | None:
        """Signed tuning correction if the cut contains a possible clock line."""
        step = rate_hz / 10
        multiple = round(offset / step)
        residual = multiple * step - offset
        if abs(multiple) not in (1, 3) or abs(residual) > width_hz / 2:
            return None
        return residual

    def examine(self, subject: Channel, context: Context) -> Iterator[Evidence]:
        if not self.wants(subject.candidate) or len(subject.times) != 1 or subject.seconds < 1:
            return
        offset = subject.centre_hz - context.centre_hz
        residual = self.grid_error(offset, context.rate_hz, subject.candidate.width_hz)
        if residual is None:
            return
        rate = subject.rate_hz
        ripple = context.rate_hz / RIPPLE_SAMPLES
        if abs(residual) + ripple >= rate / 2:
            return

        # Check the whole cut in short blocks. Allow a few Hz for the channel
        # bank's rounding of the requested tuning to its nearest FFT bin.
        iq = subject.iq
        blocks = int(subject.seconds * 50)
        starts = np.arange(blocks) * iq.size // blocks
        lengths = np.diff(np.append(starts, iq.size))
        time = np.arange(iq.size) / rate
        tone = iq * np.exp(-2j * np.pi * residual * time)
        means = np.add.reduceat(tone, starts) / lengths
        power = subject.envelope**2
        levels = np.add.reduceat(power, starts) / lengths
        if levels.min() <= 0 or levels.max() > 1.5 * levels.min():
            return
        fraction = abs(means) ** 2 / levels
        if fraction.min() < 0.8 or fraction.mean() < 0.9:
            return
        if np.max(abs(np.angle(means[1:] * means[:-1].conj()))) > 0.7:
            return

        # Subtract the local mean before projecting. Otherwise a pure carrier
        # leaks into a fractional number of cycles. Require the ripple to add
        # in phase across blocks, well above its incoherent power.
        ac = power - np.repeat(levels, lengths)
        parts = np.add.reduceat(ac * np.exp(-2j * np.pi * ripple * time), starts)
        peak = abs(parts.sum())
        if not 0.004 < peak / power.sum() < 0.05 or peak**2 < 16 * np.vdot(parts, parts).real:
            return
        facts = {"ripple": ripple, "carrier_fraction": float(fraction.mean())}
        yield Evidence(self.types[0], Certainty.LIKELY, facts=facts)


DETECTORS = (SampleClock(),)
