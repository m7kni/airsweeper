"""Homematic-style wake-up timing, not device or message identification.

TI CC1101 data sheet SWRS061, packet handling and modem registers: an empty
TX FIFO extends the alternating preamble until the packet arrives. The
public AskSin++ radio profile (pa-pa/AskSinPP, 21bab8b9, Radio-CC1101.h,
CC1101 initialisation and sndData) waits 10 + 350 ms in burst mode. With
26 MHz, MDMCFG4/3 C8/93 and DEVIATN 34 give 9.993 kbaud and 19.04 kHz
2-FSK deviation. The repeated E9CA alone is shared with other radios.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from typing import Literal

import numpy as np

from airsweeper.channel import Channel
from airsweeper.detectors.base import Context
from airsweeper.detectors.srd import _bits, _box, _bursts, _find, _packet_period
from airsweeper.model import Candidate, Certainty, Evidence, Fact

_SYNC = _bits(f"{0xE9CAE9CA:032b}")


class Homematic:
    """Measure the wake-up preamble up to sync, without interpreting the body."""

    name = "homematic"
    version = 1
    types = ("homematic",)
    scope: Literal["channel"] = "channel"
    needs = ()
    facts: Mapping[str, Fact] = {"preamble_ms": Fact(unit="ms", low=350, high=370)}

    def wants(self, candidate: Candidate) -> bool:
        return 30_000 <= candidate.width_hz <= 110_000 and candidate.on_air_s >= 0.33

    def examine(self, subject: Channel, context: Context) -> Iterator[Evidence]:
        rate = subject.rate_hz
        if rate < 60_000:
            return
        for burst in _bursts(subject):
            # Require an observed leading edge, not a clipped longer transmission.
            if burst.seconds < 0.35 or burst.lead_s < 0.0001:
                continue
            # Fit only the preamble. Stop looking just beyond the latest
            # possible sync, even when more packets follow without a gap.
            track = _box(burst.track[: round(rate * 0.374)], rate * 0.00006)
            training = track[: round(rate * 0.34)]
            low, high = np.percentile(training, [10, 90])
            if not 32_000 <= high - low <= 46_000:
                continue
            centre = (low + high) / 2
            period = _packet_period(training, rate / 10_000, 0.005)
            for phase in range(8):
                grid = np.arange(phase * period / 8, track.size, period).astype(int)
                samples = track[grid[grid < track.size]]
                bits = (samples > centre).astype(np.uint8)
                for end in _find(bits, _SYNC, 0):
                    n = end - _SYNC.size
                    duration = 1000 * n * period / rate
                    if not 350 <= duration <= 370:
                        continue
                    # Allow a little clock jitter and edge noise, but not an
                    # unrelated burst of the same length preceding the sync.
                    deviation = np.mean(abs(samples[:n] - centre))
                    if 16_000 <= deviation <= 22_000 and np.mean(bits[1:n] != bits[: n - 1]) > 0.98:
                        yield Evidence(
                            "homematic", Certainty.MEASURED, 0.95, {"preamble_ms": round(duration)}
                        )
                        return


DETECTORS = (Homematic(),)
