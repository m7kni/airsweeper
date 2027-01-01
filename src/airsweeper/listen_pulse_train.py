"""Time on the air of a repeated twelve-cell pulse train, the type `pulse-12`.

The transmitter can send a bare carrier before and after its words. The measured time is that of the
whole transmission, not of the words alone, as far as the samples go. A row that says `complete:
false` gives a least length. One word is a short pulse, twelve pulse widths and a gap, 24 cells in
all, sent again and again on one grid. The widths are empirical and the same as in detectors.telemetry, which only names the
type. This module keeps its own copy, because an edit there would leave finished cuts unmarked.
There is no checksum. The widths are not interpreted; corroborated repeated words are kept
as private partial codewords with `frame_hex`.
"""

import math
from typing import Any

import numpy as np
from scipy import ndimage, signal

from airsweeper.listen_tones import partial

NAME = "listen_pulse_train"
VERSION = 2
MODES = ("pulse-12",)
_FS = 25_000
_CELL = _FS / 472.2
_REPEATS = 4  # as in detectors.telemetry. Fewer equal words can be chance
_OFFSET_HZ = 2500  # beyond this the train belongs to a channel beside this one
_STEP = _FS // 1000
_GAP = 20  # steps. The harvest also ends an energy row after a gap of 20 ms


def _words(track):
    """Yield the end of the start pulse, the cell length and the long cells of each word."""
    on = ndimage.median_filter(track > 1500, 5)
    edges = np.flatnonzero(np.diff(np.r_[False, on, False])).reshape(-1, 2)
    lengths = edges[:, 1] - edges[:, 0]
    edges = edges[(lengths >= 0.2 * _CELL) & (lengths <= 0.78 * _CELL)]
    for group in np.split(edges, np.flatnonzero(np.diff(edges[:, 1]) > 1.5 * _CELL) + 1):
        if len(group) != 13:
            continue
        steps = np.diff(group[:, 1])
        cell = float(steps.mean())
        if abs(cell / _CELL - 1) > 0.02 or np.max(abs(steps - cell)) > 0.1 * _CELL:
            continue
        widths = (group[:, 1] - group[:, 0]) / cell
        long = widths[1:] > 0.47
        if widths[0] <= 0.45 and np.max(abs(widths[1:] - np.where(long, 0.63, 0.30))) <= 0.1:
            yield int(group[0, 1]), cell, long


def _chains(track):
    """Yield the first and last sample, the words and the cell length of each run of equal words."""
    smooth = ndimage.uniform_filter1d(track, round(0.075 * _CELL))
    level = smooth - ndimage.uniform_filter1d(smooth, round(26 * _CELL))
    for sign in (1, -1):
        chain = []
        for word in [*_words(sign * level), None]:
            if chain and word:
                spacing = (word[0] - chain[-1][0]) / (24 * word[1])
                # One word may be lost to noise. The next one then falls on the same grid.
                if (
                    round(spacing) in (1, 2)
                    and abs(spacing - round(spacing)) < 0.035
                    and np.array_equal(word[2], chain[-1][2])
                ):
                    chain.append(word)
                    continue
            if len(chain) >= _REPEATS:
                cell = float(np.median([w[1] for w in chain]))
                yield (
                    round(chain[0][0] - cell),
                    round(chain[-1][0] + 12 * cell),
                    len(chain),
                    cell,
                    chain[-1][2].copy(),
                )
            chain = [word] if word else []


def _on_air(power, first, stop):
    """Follow the carrier from the words to where it falls 6 dB below their own level."""
    first, stop = max(0, first // _STEP), min(power.size, -(-stop // _STEP))
    on = power > np.median(power[first:stop]) / 4
    on[first:stop] = True
    left, right = np.flatnonzero(on[: first + 1]), stop + np.flatnonzero(on[stop:])
    breaks = np.flatnonzero(np.diff(left) > _GAP)
    begin = left[breaks[-1] + 1] if breaks.size else left[0]
    ends = np.r_[stop - 1, right]
    breaks = np.flatnonzero(np.diff(ends) > _GAP)
    return int(begin), int(ends[breaks[0]] if breaks.size else ends[-1]) + 1


def read(iq, rate, mode):
    """Yield one measurement for each time that a train is on the air."""
    if mode not in MODES or rate < 16_000:
        raise ValueError("expected pulse-12 at 16 kS/s or more")
    x = np.asarray(iq, dtype=np.complex64)
    if x.size < 0.2 * rate:
        return
    common = math.gcd(_FS, rate)
    if rate != _FS:
        x = signal.resample_poly(x, _FS // common, rate // common)
    x = signal.oaconvolve(x, signal.firwin(101, 7000, fs=_FS).astype("f4"), mode="same")
    track = np.angle(x[1:] * x[:-1].conj()) * (_FS / (2 * np.pi))
    chains = sorted(_chains(track))
    if not chains:
        return
    size = x.size // _STEP
    power = np.mean(np.abs(x[: size * _STEP].reshape(size, _STEP)) ** 2, axis=1)
    level = ndimage.uniform_filter1d(power, 5)
    trains: list[list[Any]] = []
    for first, stop, words, cell, code in chains:
        begin, end = _on_air(level, first, stop)
        if trains and begin < trains[-1][1]:
            # A fade or a click can split the words of one train. The carrier did not stop.
            last = trains[-1]
            last[1], last[2] = max(last[1], end), last[2] + words
            for entry in last[4]:
                if np.array_equal(entry[0], code):
                    entry[1] += words
                    break
            else:
                last[4].append([code, words])
        else:
            trains.append([begin, end, words, cell, [[code, words]]])
    for begin, end, _words, cell, codes in trains:
        # The pulses are not even about the carrier, so a mean would sit beside it.
        offset = float(np.median(track[begin * _STEP : end * _STEP]))
        if abs(offset) > _OFFSET_HZ:
            continue
        level_db = 10 * math.log10(max(float(np.mean(power[begin:end])), 1e-20))
        duration = (end - begin) * _STEP / _FS
        complete = begin > 0 and end < size
        for code, repeats in codes:
            row = partial(
                code.astype(np.uint8),
                {
                    "modulation": "2-FSK",
                    "symbol_rate": round(_FS / cell, 1),
                    "repeats": repeats,
                    "offset_hz": round(offset),
                    "duration_s": duration,
                    "complete": complete,
                },
                "repeat_only",
            )
            row["certainty"] = "measured"
            row["timing"] = "measurement"
            row["level_db"] = level_db
            row["duration_s"] = duration
            yield begin * _STEP / _FS, None, row
