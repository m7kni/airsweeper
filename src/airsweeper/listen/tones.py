"""Private FM calling tones. ITU-T Q.23/Q.24 and the selcall tables in detectors.tones.

The sweep counts tones only. Here the operator has opted into message content.
Use the same frequency estimator but require a clean run for every printed digit.
There is no checksum: never label these messages as checked data.
"""

from datetime import timedelta

import numpy as np

from airsweeper.channel import Channel
from airsweeper.detectors import tones
from airsweeper.listen.bank import RATE
from airsweeper.model import Candidate, Span

_KEYS = "123A456B789C*0#D"
# In numeric order. CCIR and EEA use the same digit and repeat frequencies.
_NUMERIC = (1981, 1124, 1197, 1275, 1358, 1446, 1540, 1640, 1747, 1860, 2110)
_TABLES = {
    "ccir": np.array(_NUMERIC, float),
    "eea": np.array(_NUMERIC, float),
    "zvei": np.array((*tones._ZVEI[:10], tones._ZVEI[14]), float),
}


def _pairs(spectra):
    lo, a = spectra.strongest(640, 1010)
    hi, b = spectra.strongest(1140, 1720)
    row, low_error = tones._nearest(lo, tones.LOW)
    column, high_error = tones._nearest(hi, tones.HIGH)
    twist = 10 * np.log10(np.maximum(b, 1e-9) / np.maximum(a, 1e-9))
    scale = 2 * np.pi * 300e-6
    emphasis = 10 * np.log10((1 + (scale * hi) ** 2) / (1 + (scale * lo) ** 2))
    valid = (low_error < 0.015) & (high_error < 0.015) & (a + b > 0.8)
    valid &= np.minimum(abs(twist), abs(twist - emphasis)) < 9
    for digit, first, end in tones._runs(np.where(valid, row * 4 + column, -1)):
        if tones.Dtmf.SHORTEST <= end - first <= tones.Dtmf.LONGEST:
            yield "dtmf", _KEYS[digit], first, end


def _single(spectra):
    freq, share = spectra.strongest(600, 2900)
    for name, table in _TABLES.items():
        system = tones.SYSTEMS[name]
        index, away = tones._nearest(freq, table)
        runs = tones._runs(np.where((away < 0.018) & (share > 0.5), index, -1))
        for digit, first, end in runs:
            seconds = (end - first) * tones.HOP / tones.RATE
            if not system.shortest_s <= seconds <= system.longest_s:
                continue
            if np.count_nonzero((away[first:end] < 0.01) & (share[first:end] > 0.85)) >= 2:
                yield name, str(digit) if digit != 10 else "E", first, end


def _symbols(iq):
    # Own symbols by their centre, with enough guard for the longest accepted
    # pair. A sequence can span any number of processing blocks.
    step = 4 * RATE
    for start in range(0, len(iq), step):
        base = max(0, start - 2 * RATE)
        data = iq[base : start + step + 2 * RATE]
        spans = (Span(0, len(data) / RATE),)
        candidate = Candidate(-1, -6250, 6250, 0, 10, 0, 1, spans)
        spectra = next(iter(tones._audio(Channel(candidate, RATE, data, spans, 0))), None)
        if spectra is None:
            continue
        for name, digit, first, end in sorted(
            [*_pairs(spectra), *_single(spectra)], key=lambda row: row[2]
        ):
            left = base + (first * tones.HOP + tones.WINDOW // 2) * (RATE // tones.RATE)
            right = left + (end - first) * tones.HOP * (RATE // tones.RATE)
            if start <= (left + right) // 2 < start + step:
                yield name, digit, left, right


def _sequences(iq):
    active = {}
    for name, digit, left, right in _symbols(iq):
        digits, start, last = active.get(name, ("", left, left))
        gap = (left - last) / RATE
        if name == "dtmf":
            if not 0.015 <= gap <= 0.5 or len(digits) == 64:
                if len(digits) >= 3:
                    yield name, digits, start
                digits = ""
        elif gap > 0.02:
            digits = ""
        if digit == "E":
            if not digits:
                continue
            digit = digits[-1]
        active[name] = digits + digit, start if digits else left, right
        if name != "dtmf" and len(digits) == 4:
            yield name, digits + digit, start
            del active[name]
    if "dtmf" in active:
        digits, start, _ = active["dtmf"]
        if len(digits) >= 3:
            yield "dtmf", digits, start


def messages(iq, cut, hz):
    """Return private message rows timed on the original recording clock."""
    for mode, digits, sample in _sequences(iq):
        yield {
            "mode": mode,
            "decoder": "fm-tones",
            "decoder_version": 2,
            "utc": (cut.start + timedelta(seconds=sample / RATE)).isoformat(),
            "frequency_hz": hz,
            "sample_offset": cut.first + round(sample * cut.rate / RATE),
            "passed": None,
            "certainty": "measured",
            "partial_decode": {"reason": "no_check", "fields": ["digits"]},
            "decoded": {"type": "calling tones", "digits": digits},
        }
