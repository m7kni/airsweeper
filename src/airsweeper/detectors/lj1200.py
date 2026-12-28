"""LJ1200 tower trains: audio FSK near 1200 Bd on narrow FM, in rows of 80 symbols.

Format references are DSheirer/sdrtrunk (SyncPattern, CRCLJ and LJ1200Message) and, for the
second row layout, the BCH(63,45) generator in Jiang, A Practical Guide to Error-Control
Coding Using MATLAB. The shared reader checks each row. Only counts leave this module.

A row holds a 16-bit sync and a 16-bit CRC, or the sync, 18 BCH bits and four parity bits.
Twenty seconds hold 384,000 starts over both clocks and all timings, so noise gives one
checked row in about 11,000 recordings. That is too often. A train repeats on a fixed grid,
so a second checked row must stand a whole number of rows away, within ten rows. About 5,120
starts are near enough, which brings noise to about one recording in nine billion.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from typing import Literal

from airsweeper import listen_lj1200
from airsweeper.channel import Channel
from airsweeper.detectors.base import Context
from airsweeper.detectors.fourfsk import wants_narrow
from airsweeper.model import Candidate, Certainty, Evidence, Fact, score_count

ROW_S = 80 / 1200
ROWS = 10  # the farthest partner
SLACK = 0.1  # rows. Ten rows at 1190 Bd are 0.08 rows longer than at 1200 Bd.


def _on_grid(first: float, second: float) -> bool:
    rows = abs(second - first) / ROW_S
    return 1 <= round(rows) <= ROWS and abs(rows - round(rows)) <= SLACK


class Tower:
    name = "lj1200"
    version = 1
    scope: Literal["channel"] = "channel"
    types = ("lj1200",)
    needs: tuple[str, ...] = ()
    facts: Mapping[str, Fact] = {"frames": Fact("", 2, 10_000)}

    def wants(self, candidate: Candidate) -> bool:
        return wants_narrow(candidate)

    def examine(self, subject: Channel, context: Context) -> Iterator[Evidence]:
        if subject.rate_hz < 12_500:
            return
        frames = 0
        for piece in subject.pieces:
            rows = listen_lj1200.read(subject.iq[piece], subject.rate_hz, listen_lj1200.NAME)
            times = [at for at, _, _ in rows]
            frames += sum(any(_on_grid(at, other) for other in times) for at in times)
        if frames:
            yield Evidence("lj1200", Certainty.DECODED, score_count(frames, 2), {"frames": frames})


DETECTORS = (Tower(),)
