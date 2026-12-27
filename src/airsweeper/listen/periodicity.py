"""Empirical timing measurements on one narrow tuning. No service or band inference."""

from __future__ import annotations

import numpy as np

from airsweeper.channel import Channel
from airsweeper.detectors.base import Context
from airsweeper.detectors.sample_clock import SampleClock
from airsweeper.listen_paging import spectral_peak


def _line(values, rate, expected):
    # Compare a possible clock with its double. They may both be harmonics.
    # Require a coherent peak, clear of the local background in this burst.
    best = 0.18
    found = None
    for hz in expected:
        ratio, share = spectral_peak(values, hz / rate, minimum=best)
        if share > best:
            best = share
            found = round(hz * ratio, 1)
    return found


def _rates(iq, rate):
    # Leave a bin at either edge for the energy detector's rounding and
    # the filter transient. Differentiate a smoothed discriminator.
    edge = rate // 200
    iq = iq[edge:-edge]
    step = np.angle(iq[1:] * iq[:-1].conj()) * (rate / (2 * np.pi))
    if abs(step.mean()) > 1500:
        return {}
    smooth = np.convolve(step, np.ones(3) / 3, "valid")
    transitions = (smooth[2:] - smooth[:-2]) ** 2
    lines = {}
    if hz := _line(transitions, rate, (4800, 5000)):
        lines["transition_hz"] = hz
    if hz := _line(abs(iq) ** 2, rate, (9600, 10000)):
        lines["power_hz"] = hz
    return lines


def measure(channel: Channel, centre: int, rate: int, bursts: list[dict]) -> None:
    """Attach measured lines to energy only. Never propagate across a cut."""
    if len(bursts) == 1 and bursts[0]["duration_s"] == channel.seconds and channel.seconds >= 1:
        context = Context(centre, rate, channel.seconds)
        for hit in SampleClock().examine(channel, context):
            bursts[0]["facts"]["clock"] = {
                "certainty": "likely",
                "reason": "Carrier and power ripple follow the recording clock",
                "ripple_hz": hit.facts["ripple"],
                "carrier_fraction": hit.facts["carrier_fraction"],
            }
        return
    # A wide filter can turn the beat between adjacent carriers into a line.
    if not 9000 <= channel.candidate.width_hz <= 12500 or channel.rate_hz != 25000:
        return
    measured = []
    origin = round(channel.times[0].start * rate)
    for item in bursts:
        if not 0.03 <= item["duration_s"] <= 0.15:
            continue
        first = round((item["sample_offset"] - origin) * channel.rate_hz / rate)
        stop = first + round(item["duration_s"] * channel.rate_hz)
        if lines := _rates(channel.iq[first:stop], channel.rate_hz):
            item["facts"]["periodicity"] = lines
            measured.append(item)
    if len(measured) < 4:
        return
    gaps = np.diff([item["sample_offset"] for item in measured]) * (1000 / rate)
    interval = float(np.median(gaps))
    if max(abs(gaps - interval)) <= 5:
        for item in measured:
            item["facts"]["periodicity"]["interval_ms"] = round(interval, 2)
