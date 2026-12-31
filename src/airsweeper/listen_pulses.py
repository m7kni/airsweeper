"""Measured short-range formats. No payload or checksum is inferred from repeats."""

import numpy as np
from scipy import ndimage, signal

from airsweeper.detectors import burst_formats, polled_fsk, srd

NAME = "listen_pulses"
VERSION = 4
MODES = ("repeated-ppm", "fsk-30000", "fsk-2504", "polled-20000")


def read(iq, rate, mode):
    if mode not in MODES:
        raise ValueError("unknown pulse format")
    x = np.asarray(iq, dtype=np.complex64)
    if mode == "fsk-2504":
        duration = srd.PATTERN.symbols / srd.PATTERN.baud
        if rate < 250000:
            return
        step = round(rate)
        for i in range(0, len(x), step):
            part = x[i : i + step + round(0.002 * rate)]
            if len(part) >= duration * rate:
                for t, check, row in _pattern(part, rate):
                    if t < 1:
                        yield (i / rate) + t, check, row
        return
    if mode == "polled-20000":
        step = round(rate)
        for i in range(0, len(x), step):
            for t, word in polled_fsk.calls(x[i : i + step + round(0.02 * rate)], rate):
                if t < 1:
                    yield (
                        i / rate + t,
                        None,
                        {
                            "certainty": "measured",
                            "modulation": "2-FSK",
                            "symbol_rate": polled_fsk.BAUD,
                            "frame_bits": word.size,
                            "blank": not word[polled_fsk.FIELD].any(),
                            "duration_s": polled_fsk.SECONDS,
                        },
                    )
        return
    ppm = mode == "repeated-ppm"
    if rate < (80000 if ppm else 125000):
        return
    taps = burst_formats._ppm_taps(rate) if ppm else None
    step = round(rate)
    previous = {}
    overlap = round((0.32 if ppm else 0.015) * rate)
    for i in range(0, len(x), step):
        part = x[i : i + step + overlap]
        if len(part) < rate * (0.035 if ppm else 0.009):
            break
        if taps is not None:
            for start, bits, offset in burst_formats._ppm_bursts(part, rate, taps):
                if start < step:
                    at = i + start
                    last = previous.get(bits)
                    previous[bits] = at
                    if (
                        last is not None
                        and at - last <= step
                        and _continuous_train(x[last:at], rate)
                    ):
                        continue
                    yield (
                        float(at / rate),
                        None,
                        {
                            "certainty": "measured",
                            "modulation": "OOK",
                            "row_bits": bits,
                            "minimum_copies": next(
                                fmt.repeats for fmt in burst_formats._FORMATS if fmt.bits == bits
                            ),
                            "offset_hz": offset,
                        },
                    )
        else:
            spec = burst_formats.LENGTH_FSK
            for start, offset, length in spec.bursts(part, rate):
                if start < step:
                    yield (
                        float((i + start) / rate),
                        None,
                        {
                            "certainty": spec.certainty.name.lower(),
                            "modulation": "2-FSK",
                            "symbol_rate": spec.baud,
                            "sync": spec.sync.hex().upper(),
                            "length": length,
                            "offset_hz": round(offset),
                        },
                    )


def _continuous_train(iq, rate):
    # A new one-second cut may start part-way through the same train.
    # Even the longest separator with tolerance lasts under 5 ms. Keep
    # nearby trains separate when there is a quiet gap between them.
    gap = round(0.005 * rate)
    # Match the pulse detector's background-relative power threshold.
    # A steady carrier can keep the envelope high even between trains.
    power = ndimage.uniform_filter1d(abs(iq) ** 2, max(1, round(52e-6 * rate)))
    low, high = np.percentile(power, [8, 99.6])
    peaks = ndimage.maximum_filter1d(power, gap, mode="constant", cval=np.inf)
    return peaks.min() > low + 0.31 * (high - low)


def _pattern(x, rate):
    # The shorter packet can sit below another transmitter's envelope threshold.
    # Search at every phase on a five-sample clock, independent of burst power.
    rule = srd.PATTERN
    clock = round(5 * rule.baud)
    if rate != clock:
        x = signal.resample_poly(x, clock, rate)
    taps = signal.firwin(37, 103000, fs=clock).astype("f4")
    y = signal.oaconvolve(x, taps, mode="same")
    track = ndimage.uniform_filter1d(np.angle(y[1:] * y[:-1].conj()) * (clock / (2 * np.pi)), 4)
    prefix = rule.marker.tobytes()
    hits = []
    for phase in range(5):
        v = track[phase::5]
        stream = (v > 0).tobytes()
        pos = stream.find(prefix, rule.preamble)
        while pos >= 0:
            first = pos - rule.preamble
            if next(srd._pattern(v[first : first + rule.symbols]), None):
                hits.append((phase + first * 5) / clock)
            pos = stream.find(prefix, pos + 1)
    last = -1.0
    for t in sorted(hits):
        if t - last > 1 / rule.baud:
            yield (
                t,
                None,
                {
                    "certainty": "measured",
                    "modulation": "2-FSK",
                    "symbol_rate": rule.baud,
                    "frame_bits": rule.frame_bits,
                    "sync": rule.sync,
                },
            )
            last = t
