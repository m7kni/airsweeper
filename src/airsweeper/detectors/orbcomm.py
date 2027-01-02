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
            and 3000 <= candidate.width_hz <= 25000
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
            # Squaring collapses the two opposite turns onto one line. Follow
            # that line through a Doppler sweep before slicing the data.
            power = np.mean(np.abs(steps) ** 2)
            block = 32
            count = steps.size // block
            if count < 2 or power <= 0:
                continue
            blocks = (steps**2)[: count * block].reshape(count, block).mean(axis=1)
            strength = float(np.mean(np.abs(blocks)) / power)
            if strength <= 0.4:
                continue
            theta = np.unwrap(np.angle(-blocks))
            centres = (np.arange(count) + 0.5) * block
            x = np.arange(steps.size)
            phase = np.interp(x, centres, theta)
            before, after = x < centres[0], x > centres[-1]
            phase[before] = theta[0] + (theta[1] - theta[0]) / block * (x[before] - centres[0])
            phase[after] = theta[-1] + (theta[-1] - theta[-2]) / block * (x[after] - centres[-1])
            aligned = steps * np.exp(-0.5j * phase)
            # Reject BPSK and other real-turn signals, not just weak axes.
            if np.mean(np.abs(aligned.imag)) <= 0.5 * np.mean(np.abs(aligned)):
                continue
            if _paired(aligned.imag > 0):
                yield Evidence(
                    "orbcomm",
                    Certainty.MEASURED,
                    min(1.0, strength),
                    {"rate": RATE, "frame_ms": 1000, "carries": "data"},
                )
                return


DETECTORS = (Orbcomm(),)
