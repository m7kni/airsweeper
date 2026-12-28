"""Measure ORBCOMM STX broadcast frame timing without the outside packet listener.

ORBCOMM System Overview, subscriber downlink: symmetric DPSK at 4,800 bit/s
near 137 MHz. The framing contract is the one in listen_space.signalling:
600 bytes per frame, 24-byte sync packet (0x65), both running sums zero mod 256.
Only look for pairs of those packets a second apart. No fields are interpreted.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Literal

import numpy as np
from numpy.typing import NDArray
from scipy.signal import resample_poly

from airsweeper.channel import Channel
from airsweeper.detectors.base import Context
from airsweeper.model import Candidate, Certainty, Evidence, Fact

RATE = 4800
SPS = 8
FRAME = 600 * 8
SYNC = 24 * 8


def _paired(bits: NDArray[np.bool_]) -> bool:
    """Try the two polarities and both octet orders, consistent across both syncs."""
    windows = np.lib.stride_tricks.sliding_window_view(bits, SYNC)
    starts = np.packbits(windows[:, :8], axis=1).ravel()
    for order, marker in (("little", 0xA6), ("big", 0x65)):
        for invert in (0, 255):
            match = starts == (marker ^ invert)
            at = np.flatnonzero(match[:-FRAME] & match[FRAME:])
            if not at.size:
                continue
            pairs = windows[np.stack((at, at + FRAME), axis=1)]
            packets = np.packbits(pairs, axis=-1, bitorder=order) ^ invert
            sums = packets.cumsum(axis=-1)
            valid = ((sums[..., -1] | sums.sum(axis=-1)) & 255) == 0
            if valid.all(axis=1).any():
                return True
    return False


class Orbcomm:
    """A sweep reports timing only, never a decoded packet or content."""

    name = "orbcomm"
    version = 1
    scope: Literal["channel"] = "channel"
    types = ("orbcomm",)
    needs: tuple[str, ...] = ()
    facts: Mapping[str, Fact] = {
        "rate": Fact("symbols/s", 4700, 4900),
        "frame_ms": Fact("ms", 990, 1010),
    }

    def wants(self, candidate: Candidate) -> bool:
        return (
            137_000_000 <= candidate.centre_hz <= 138_000_000
            and 3000 <= candidate.width_hz <= 15000
            and candidate.longest_s >= 1.04
        )

    def examine(self, subject: Channel, context: Context) -> Iterable[Evidence]:
        piece = max(subject.pieces, key=lambda s: s.stop - s.start, default=slice(0, 0))
        iq = subject.iq[piece][: 4 * subject.rate_hz]
        if iq.size < subject.rate_hz:
            return
        samples = resample_poly(iq, RATE * SPS, subject.rate_hz)
        for offset in range(SPS):
            symbols = samples[offset::SPS]
            if symbols.size <= FRAME + SYNC:
                continue
            steps = symbols[1:] * symbols[:-1].conj()
            # Squaring collapses the two opposite turns onto one line. Its angle
            # tracks the residual tuning error without needing carrier lock.
            axis = np.mean(steps**2)
            power = np.mean(np.abs(steps) ** 2)
            # Accept up to a half survey bin of centre error (600 Hz at
            # this rate) but not a centred BPSK signal or a weak axis.
            if axis.real >= 0 or abs(axis) <= 0.4 * power:
                continue
            aligned = steps * np.exp(-0.5j * np.angle(-axis))
            if _paired(aligned.imag > 0):
                yield Evidence(
                    "orbcomm",
                    Certainty.MEASURED,
                    float(min(1.0, abs(axis) / power)),
                    {"rate": RATE, "frame_ms": 1000, "carries": "data"},
                )
                return


DETECTORS = (Orbcomm(),)
