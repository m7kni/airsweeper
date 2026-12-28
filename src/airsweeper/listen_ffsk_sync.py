"""Time on the air of 1200 baud FFSK bursts with the word 3B28, the type `ffsk-3b28`.

A one is a cycle of 1200 Hz, a zero one and a half cycles of 1800 Hz, on FM. The word follows
alternating bits. MPT 1327 uses it on traffic channels, but these bursts need not hold its
codewords and no check is known for them. So this module matches the training and the word, measures
the burst that holds them, and returns none of the bits that follow. The mode `mpt` reads and checks
MPT 1327 itself.
"""

import math

import numpy as np
from scipy import ndimage, signal

NAME = "listen_ffsk_sync"
VERSION = 1
MODES = ("ffsk-3b28",)
_FS = 24_000
_BIT = _FS // 1200
_WORD = 0x3B28
_TRAINING = 16
_BITS = [1, 0] * (_TRAINING // 2) + [_WORD >> k & 1 for k in range(15, -1, -1)]
_WHOLE = 0.5  # share of the amplitude that fits training and word
_WRONG = 3  # bits of the word. Some other words fit the waveform at 0.8 of its own fit
_STEP = _FS // 1000
_GAP = 10  # steps


def _pattern():
    """The two tones of training and word as one rotating phase."""
    wave = np.exp(2j * np.pi * np.cumsum(np.repeat(np.where(_BITS, 1200, 1800), _BIT) / _FS))
    return wave - wave.mean()  # the carrier's offset is not part of the pattern


_WAVE = _pattern()


def _fit(track, wave):
    """How well the track fits at each start, from 0 to 1, for any phase of the tones."""
    size = wave.size
    found = abs(signal.oaconvolve(track, wave[::-1].conj(), mode="valid"))
    ones = np.ones(size) / size
    mean = signal.oaconvolve(track, ones, mode="valid")
    power = signal.oaconvolve(track * track, ones, mode="valid") - mean**2
    return found * math.sqrt(2) / (size * np.sqrt(np.maximum(power, 1.0)))


def _errors(track, start):
    """Bits of the word that come out wrong, each decided by its stronger tone."""
    first = start + _TRAINING * _BIT
    cells = track[first : first + 16 * _BIT].reshape(16, _BIT)
    turns = np.exp(2j * np.pi * np.outer(np.arange(_BIT) / _FS, (1200, 1800)))
    one, zero = abs((cells - track[start : first + 16 * _BIT].mean()) @ turns).T
    return np.count_nonzero((one > zero) != np.array(_BITS[_TRAINING:], bool))


def _starts(track):
    fit = np.r_[0, _fit(track, _WAVE), 0]
    peaks, _ = signal.find_peaks(fit, height=_WHOLE, distance=len(_BITS) * _BIT)
    return [p for p in (peaks - 1).tolist() if _errors(track, p) <= _WRONG]


def _on_air(power, floor, first, stop):
    """Follow the carrier both ways to halfway, in decibels, between its own level and the floor."""
    level = float(np.median(power[first:stop]))
    on = power > min(max(math.sqrt(level * floor), level / 4), level / 2)
    on[first:stop] = True
    left = np.flatnonzero(on[:stop])
    right = np.flatnonzero(on[first:]) + first
    breaks = np.flatnonzero(np.diff(left) > _GAP)
    begin = left[breaks[-1] + 1] if breaks.size else left[0]
    breaks = np.flatnonzero(np.diff(right) > _GAP)
    return int(begin), int(right[breaks[0]] if breaks.size else right[-1]) + 1


def read(iq, rate, mode):
    """Yield one measurement for each burst that holds the training and the word."""
    if mode not in MODES or rate < 16_000:
        raise ValueError("expected ffsk-3b28 at 16 kS/s or more")
    x = np.asarray(iq, dtype=np.complex64)
    if x.size < 0.05 * rate:
        return
    common = math.gcd(_FS, rate)
    if rate != _FS:
        x = signal.resample_poly(x, _FS // common, rate // common)
    x = signal.oaconvolve(x, signal.firwin(161, 6000, fs=_FS).astype("f4"), mode="same")
    track = np.angle(x[1:] * x[:-1].conj()) * (_FS / (2 * np.pi))
    # Clicks in weak signals reach half the sample rate. The tones deviate far less.
    starts = _starts(np.clip(track, -5000, 5000))
    if not starts:
        return
    size = x.size // _STEP
    power = np.mean(np.abs(x[: size * _STEP].reshape(size, _STEP)) ** 2, axis=1)
    smooth = ndimage.uniform_filter1d(power, 5)
    floor = max(0.0, float(np.percentile(smooth, 10)))  # a running sum can end below zero
    bursts = []
    for start in starts:
        begin, end = _on_air(
            smooth, floor, start // _STEP, min(size, start // _STEP + len(_BITS) * 1000 // 1200)
        )
        if bursts and begin < bursts[-1][1]:
            bursts[-1][1] = max(bursts[-1][1], end)
            bursts[-1][2] += 1
        else:
            bursts.append([begin, end, 1])
    for begin, end, words in bursts:
        yield (
            begin * _STEP / _FS,
            None,
            {
                "certainty": "measured",
                "modulation": "FFSK",
                "symbol_rate": 1200,
                "sync_words": words,
                "offset_hz": round(float(np.median(track[begin * _STEP : end * _STEP]))),
                "duration_s": (end - begin) * _STEP / _FS,
                "level_db": 10 * math.log10(max(float(np.mean(power[begin:end])), 1e-20)),
                # False where the samples begin or end during the burst.
                "complete": begin > 0 and end < size,
            },
        )
