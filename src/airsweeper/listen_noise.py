"""Analytical recording-level noise bounds for verified private frames.

Each reader supplies the effective number of independent check bits a random
noise trial must match and the number of trials it makes per second. The union
bound over the whole recording must stay below one false pass in a million
before the reader promotes a checked frame from measured to decoded.
"""

from __future__ import annotations

import math

from airsweeper.detectors.base import Context
from airsweeper.model import Certainty

NOISE_FALSE_PASS = 1e-6
_LOG2_LIMIT = math.log2(NOISE_FALSE_PASS)


def bound(
    context: Context | None,
    *,
    seconds: float,
    bits: float,
    trials_per_second: float,
) -> Certainty:
    duration = max(0.0, context.seconds if context is not None else seconds)
    trials = max(1.0, trials_per_second * duration)
    if math.log2(trials) - bits < _LOG2_LIMIT:
        return Certainty.DECODED
    return Certainty.MEASURED


def label(
    context: Context | None,
    *,
    seconds: float,
    bits: float,
    trials_per_second: float,
) -> str:
    return bound(
        context,
        seconds=seconds,
        bits=bits,
        trials_per_second=trials_per_second,
    ).name.lower()
