"""Slow vehicle tracking format, not evidence of a particular sender or event.

WO1997045962A1, paragraphs 41 and 57 (Figure 5): VHF FSK, 55.8 Bd,
2.5 kHz deviation and two dotting/flag/null markers around a 63-bit word.
The 17.92 ms clock, upper tone as one, extra edge symbol and BCH generator
are properties of the variant checked here, not claims about the patent.
"""

from __future__ import annotations

import json
from collections.abc import Iterator, Mapping
from typing import Literal

from airsweeper import listen_slowlink
from airsweeper.channel import Channel
from airsweeper.detectors.base import Context
from airsweeper.detectors.fourfsk import wants_narrow
from airsweeper.model import Candidate, Certainty, Evidence, Fact


class SlowLink:
    name = "slowlink"
    version = 2
    scope: Literal["channel"] = "channel"
    types = ("slowlink",)
    needs: tuple[str, ...] = ()
    facts: Mapping[str, Fact] = {"symbol_ms": Fact("ms", 17, 19), "checked": Fact(flag=True)}

    def wants(self, candidate: Candidate) -> bool:
        return wants_narrow(candidate) and candidate.on_air_s >= 1.39

    def examine(self, subject: Channel, context: Context) -> Iterator[Evidence]:
        content = []
        periods = []
        for piece in subject.pieces:
            steps = subject.phase_step_hz[piece.start : piece.stop - 1]
            for _, period, item in listen_slowlink.frames(steps, subject.rate_hz):
                periods.append(period)
                content.append(json.dumps(item, sort_keys=True))
        if content:
            yield Evidence(
                "slowlink",
                Certainty.DECODED,
                1.0,
                {"symbol_ms": round(sum(periods) / len(periods), 3), "checked": True},
                content=tuple(content),
            )


DETECTORS = (SlowLink(),)
