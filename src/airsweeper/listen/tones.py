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
_DTMF_DIGITS = 64
_DTMF_GAP = 0.5
_LONGEST_DIGIT = tones.Dtmf.LONGEST * tones.HOP / tones.RATE
# At most 64 one-second digits, including their inter-digit gaps and the
# spectral window at the far edge. A harvest lookahead never needs more.
DTMF_LOOKAHEAD = _DTMF_DIGITS * (_LONGEST_DIGIT + _DTMF_GAP) + tones.WINDOW / tones.RATE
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


def _symbols(iq, *, dtmf=True, selcall=True, deadline=None):
    # Own symbols by their centre, with enough guard for the longest accepted
    # pair. A sequence can span any number of processing blocks.
    step = 4 * RATE
    for start in range(0, len(iq), step):
        if deadline is not None and start >= deadline():
            break
        base = max(0, start - 2 * RATE)
        data = iq[base : start + step + 2 * RATE]
        spans = (Span(0, len(data) / RATE),)
        candidate = Candidate(-1, -6250, 6250, 0, 10, 0, 1, spans)
        spectra = next(iter(tones._audio(Channel(candidate, RATE, data, spans, 0))), None)
        if spectra is None:
            continue
        pairs = _pairs(spectra) if dtmf else ()
        singles = _single(spectra) if selcall else ()
        for name, digit, first, end in sorted([*pairs, *singles], key=lambda row: row[2]):
            left = base + (first * tones.HOP + tones.WINDOW // 2) * (RATE // tones.RATE)
            right = left + (end - first) * tones.HOP * (RATE // tones.RATE)
            if start <= (left + right) // 2 < start + step:
                yield name, digit, left, right


def _sequences(symbols):
    active = {}
    for name, digit, left, right in symbols:
        digits, start, last = active.get(name, ("", left, left))
        gap = (left - last) / RATE
        if name == "dtmf":
            if not 0.015 <= gap <= _DTMF_GAP or len(digits) == _DTMF_DIGITS:
                if len(digits) >= 3:
                    yield name, digits, start, last
                digits = ""
        elif gap > 0.02:
            if len(digits) >= 5:
                yield name, digits, start, last
            active.pop(name, None)
            digits = ""
        if digit == "E":
            if not digits:
                continue
            digit = digits[-1]
        active[name] = digits + digit, start if digits else left, right
    for name, (digits, start, end) in active.items():
        minimum = 3 if name == "dtmf" else 5
        if len(digits) >= minimum:
            yield name, digits, start, end


def _message(cut, hz, mode, digits, sample):
    return {
        "mode": mode,
        "decoder": "fm-tones",
        "decoder_version": 3,
        "utc": (cut.start + timedelta(seconds=sample / RATE)).isoformat(),
        "frequency_hz": hz,
        "sample_offset": cut.first + round(sample * cut.rate / RATE),
        "passed": None,
        "certainty": "measured",
        "partial_decode": {"reason": "no_check", "fields": ["digits"]},
        "decoded": {"type": "calling tones", "digits": digits},
    }


def messages(iq, cut, hz, *, dtmf=True):
    """Return private message rows timed on the original recording clock."""
    for mode, digits, sample, _ in _sequences(_symbols(iq, dtmf=dtmf)):
        yield _message(cut, hz, mode, digits, sample)


def dtmf_messages(iq, cut, hz, *, consumed: int, until: int):
    """Read onsets before until, ignoring digits already owned by the previous cut."""
    # Use symbol centres to keep a new digit that follows the old one closely,
    # even if the filter shifts the two estimates by a few milliseconds.
    first = round((consumed - cut.first) * RATE / cut.rate)
    owned_stop = round((until - cut.first) * RATE / cut.rate)
    gap = round(_DTMF_GAP * RATE)
    half_digit = round(_LONGEST_DIGIT * RATE / 2)
    last = first - gap

    def deadline():
        # Do not inspect the whole maximum tail after a settled gap. A digit
        # starting before this limit may have its centre in the next block.
        return max(owned_stop, last + gap) + half_digit

    def symbols():
        nonlocal last
        for symbol in _symbols(iq, selcall=False, deadline=deadline):
            _, _, left, right = symbol
            if (left + right) // 2 < first:
                continue
            if left >= owned_stop and left > last + gap:
                break
            last = right
            yield symbol

    for mode, digits, start, end in _sequences(symbols()):
        row = _message(cut, hz, mode, digits, start)
        if row["sample_offset"] >= until:
            break
        yield row, cut.first + round(end * cut.rate / RATE)
