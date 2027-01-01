"""Empirical burst formats without a proven full integrity check.

Slotted FSK also carries checked light replies.
The countdown trailer matches the high byte of CRC-16/IBM-3740 (RevEng
catalogue) on most bursts. A partial check never promotes a measurement.

The seven daily blocks match the factory programme in the EPH Controls
R37-RF manual. The approximate match only targets units on that factory
programme. One distinct programme cannot establish the maker.

The high tone or mark is one. Retained decisions are packed MSB first with the exact
bit count.
"""

import binascii
from itertools import pairwise

import numpy as np
from scipy import ndimage, signal

NAME = "listen_waveforms"
VERSION = 7
MODES = (
    "slotted-fsk",
    "countdown-fsk",
    "repeated-block-fsk",
    "short-sync-fsk",
    "paired-mark-ook",
)
_SLOTS = {
    (182, 40): (380, 0),
    (40, 79): (380, 1),
    (79, 79): (380, 2),
    (79, 182): (380, 3),
    (441, 169): (1220, 0),
    (169, 271): (1220, 1),
    (271, 339): (1220, 2),
    (339, 441): (1220, 3),
}
_STATE = [34, 38, 39, 52, 56, 68, 72, 92, 110]
# The wire order starts with Sunday: weekend, five weekdays, then Saturday.
_DAYS = ("sunday", "monday", "tuesday", "wednesday", "thursday", "friday", "saturday")


def _partial(start, wave, bits, name, confidence, **fields):
    frame = (
        {}
        if bits is None
        else {"frame_hex": np.packbits(bits).tobytes().hex(), "frame_bits": len(bits)}
    )
    return (
        start,
        None,
        {
            "passed": None,
            "certainty": "measured",
            "level_db": float(10 * np.log10(max(np.mean(abs(wave) ** 2), 1e-20))),
            "partial_decode": {
                "reason": "no_check",
                "corrected": 0,
                "fields": [k for k, v in fields.items() if v is not None],
            },
            "decoded": {
                "type": name,
                "confidence": float(confidence),
                **frame,
                **fields,
            },
        },
    )


def _edges(mask):
    return np.flatnonzero(np.diff(np.r_[False, mask, False])).reshape(-1, 2)


def _slotted(x):
    # Half-millisecond power bins. Reject carriers and other burst lengths
    # before trying to lock to the two-high, two-low training.
    coarse = np.mean(abs(x[: len(x) // 100 * 100].reshape(-1, 100)) ** 2, axis=1)
    if len(coarse) < 100 or np.count_nonzero(coarse > 1.8 * np.median(coarse)) < 20:
        return
    x = signal.oaconvolve(x, signal.firwin(71, 11000, fs=50000).astype("f4"), mode="same")
    power = np.mean(abs(x[: len(x) // 25 * 25].reshape(-1, 25)) ** 2, axis=1)
    floor = np.percentile(power, 15)
    edges = _edges(ndimage.binary_closing(power > 3.3 * floor, iterations=3))
    clock = np.exp(-2j * np.pi * 2400 / 50000 * np.arange(285, 700))
    starts = []
    decisions = []
    for a, b in edges:
        if not 50 <= b - a <= 64 or a < 8 or a * 25 + 1650 > len(x):
            continue
        start = int(a) * 25
        wave = x[start - 200 : start + 1650]
        track = ndimage.gaussian_filter1d(
            np.angle(wave[1:] * wave[:-1].conj()) * (50000 / (2 * np.pi)), 1.04
        )
        training = track[285:700]
        offset = training.mean()
        tone = training @ clock
        if abs(offset) > 1800 or abs(tone) < 940 * len(training):
            continue
        # Anchor the four-symbol phase to the rising carrier. Find the
        # first pair no longer opposite two symbols apart.
        phase = -np.angle(tone) * 2 / np.pi
        samples = (phase + np.arange(300) + 0.5) * 50000 / 9600
        samples += round((200 - samples[0]) * 9600 / 200000) * 200000 / 9600
        q = np.interp(samples, np.arange(len(track)), track) - offset
        changes = np.flatnonzero((q[103:125] > 0) == (q[101:123] > 0))
        if not len(changes):
            continue
        k = 103 + int(changes[0])
        if not 108 <= k <= 121 or np.sum((q[k - 93 : k] > 0) == (q[k - 95 : k - 2] > 0)) > 5:
            continue
        starts.append(start)
        decisions.append(q[k : k + 156] > 0)
    if len(starts) < 4:
        return
    symbols = np.array(decisions)
    gaps = np.diff(starts) / 50
    groups = {}
    rows = []
    for i, (before, after) in enumerate(pairwise(gaps), 1):
        for (left, right), label in _SLOTS.items():
            if abs(before - left) <= 3 and abs(after - right) <= 3:
                groups.setdefault(label, []).append(i)
                rows.append((i, label))
                break
    # No captured codewords. Learn local majorities from recurrent slots.
    # State is the direction of the nine linked changes relative to bit 34.
    forms = {}
    for label, indices in groups.items():
        words = symbols[indices]
        if label == (380, 0):
            votes = words[:, _STATE] ^ words[:, [34]]
            mask = np.median(votes, axis=0) > 0.5
            states = np.sum(words[:, _STATE] ^ mask, axis=1)
            for state, subset in enumerate((words[states <= 2], words[states >= 7])):
                if len(subset) >= 2:
                    forms[(*label, state)] = np.median(subset, axis=0) > 0.5
        elif len(indices) >= 2:
            forms[(*label, None)] = np.median(words, axis=0) > 0.5
    if len(forms) < 2:
        return
    for i, label in rows:
        bits = symbols[i]
        nearest = min(forms, key=lambda key: np.count_nonzero(bits != forms[key]))
        errors = int(np.count_nonzero(bits != forms[nearest]))
        if errors > 20 or nearest[:2] != label:
            continue
        start = starts[i]
        yield _partial(
            start / 50000,
            x[start : start + 1400],
            bits,
            "Slotted FSK",
            1 - errors / 156,
            schedule_ms=label[0],
            slot=label[1],
            nearest_form="/".join(str(v) for v in nearest if v is not None),
            state=nearest[2],
            mismatch_count=errors,
        )


def _countdown_check(bits):
    # The retained word starts at sync, after the four preamble octets.
    word = np.packbits(bits).tobytes()
    return binascii.crc_hqx(word[2:15], 0xFFFF) >> 8 == word[15]


def _countdown(x):
    # Search only powered half-millisecond bins, then sample all five phases.
    power = np.mean(abs(x[: len(x) // 250 * 250].reshape(-1, 250)) ** 2, axis=1)
    floor = np.median(power)
    active = power > 1.55 * floor
    if not active.any():
        return
    taps = signal.firwin(37, 103000, fs=500000).astype("f4")
    marker = np.unpackbits(np.array([0x25, 0x04], "u1")).tobytes()
    for a, b in _edges(ndimage.maximum_filter1d(active, 9)):
        start = int(a) * 250
        y = signal.oaconvolve(x[start : int(b) * 250 + 250], taps, mode="same")
        track = ndimage.uniform_filter1d(
            np.angle(y[1:] * y[:-1].conj()) * (500000 / (2 * np.pi)), 4
        )
        hits = []
        for phase in range(5):
            f = track[phase::5]
            stream = (f > 0).tobytes()
            pos = stream.find(marker, 32)
            while pos >= 0 and pos + 128 <= len(f):
                pre = f[pos - 32 : pos]
                bits = f[pos : pos + 128] > 0
                n = int(bits[24:28] @ [8, 4, 2, 1])
                fit = np.mean(pre * np.tile([-1, 1], 16))
                errors = np.sum((pre > 0) != np.arange(32) % 2)
                if (
                    abs(pre.mean()) < 12000
                    and 21000 < fit < 60000
                    and errors <= 2
                    and bits[23] == (n % 4 == 3)
                    and bits[30:32] @ [2, 1] == (n + 1) % 4
                ):
                    hits.append((fit, start + phase + 5 * (pos - 32), bits, n, 1 - errors / 32))
                pos = stream.find(marker, pos + 1)
        if hits:
            _, at, bits, n, confidence = max(hits, key=lambda hit: hit[0])
            yield at, bits, n, confidence


# EPH Controls R37-RF manual, factory settings in ten-minute steps.
_WEEKEND = [73, 100, 120, 120, 170, 230]
_WEEKDAY = [63, 83, 120, 120, 163, 223]
_FACTORY = np.unpackbits(np.array(_WEEKEND + _WEEKDAY * 5 + _WEEKEND, dtype="u1"))


def _programme(bits):
    # After training, sync and 14 header octets come seven days of three
    # on/off pairs. The tens give the hour, the units count ten-minute steps.
    days = np.packbits(bits[192:]).reshape(7, 6)
    if not (np.all(days <= 235) and np.all(days % 10 <= 5) and np.all(days[:, 1:] >= days[:, :-1])):
        return None

    def clock(value):
        return f"{int(value) // 10:02d}:{int(value) % 10 * 10:02d}"

    return [
        {
            "day": day,
            "periods": [
                {"on": clock(row[2 * pair]), "off": clock(row[2 * pair + 1])} for pair in range(3)
            ],
        }
        for day, row in zip(_DAYS, days, strict=True)
    ]


def _weekly_programme(bits):
    # Under one in 10,000 random repeated patterns matched this closely
    # in simulation, even with the same six bytes on all seven days.
    if np.count_nonzero(bits[192:] != _FACTORY) <= 92:
        return True
    return _programme(bits) is not None


def _blocks(x):
    # A 48-symbol lag must stay coherent over four successive copies.
    # A stationary carrier has no local peak. Work in ms until acquisition.
    lag = 480
    corr = ndimage.uniform_filter1d(x[lag:] * x[:-lag].conj(), 4 * lag)[::100]
    power = ndimage.uniform_filter1d(abs(x[lag:]) ** 2 + abs(x[:-lag]) ** 2, 4 * lag)[::100] / 2
    peaks = signal.find_peaks(
        abs(corr) / np.maximum(power, 1e-20), height=0.115, prominence=0.08, distance=55
    )[0]
    if not len(peaks):
        return
    header = np.r_[np.tile([1, 0], 32), np.unpackbits(np.array([0x2D, 0xD4, 55], "u1"))]
    # Both tones complete two turns per symbol. Fit the known prefix
    # coherently, then test the two repeated regions outside the fit.
    t = np.arange(880)
    offsets = np.arange(-1500, 1501, 50)
    freq = offsets[:, None] + 20000 * np.repeat(2.0 * header - 1, 10)
    refs = np.exp(2j * np.pi / 100000 * freq * t).astype("c8")
    tones = np.exp(-2j * np.pi * 0.2 * np.arange(10)[:, None] * np.array([-1, 1])).astype("c8")
    for peak in peaks:
        a = max(0, int(peak) * 100 - 5000)
        y = x[a : int(peak) * 100 + 3900]
        if len(y) < 5280:
            continue
        prefix = y[: len(y) - 5280 + 880]
        matched = abs(
            signal.fftconvolve(prefix[None, :], refs[:, ::-1].conj(), mode="valid", axes=1)
        )
        energy = ndimage.uniform_filter1d(abs(prefix) ** 2, 880)[440:-439]
        score = matched / (880 * np.sqrt(np.maximum(energy, 1e-20)))
        i, start = np.unravel_index(np.argmax(score), score.shape)
        if score[i, start] < 0.20:
            continue
        z = y[start : start + 5280] * np.exp(-2j * np.pi * offsets[i] / 100000 * np.arange(5280))
        # An alternating carrier alone can correlate with most of the prefix.
        # Require the sync and proposed length to agree in phase as well.
        h = y[start : start + 880] * refs[i].conj()
        projection = (h[640:].mean() * h[:640].mean().conjugate()).real
        if projection < 0.11 * abs(h[:640].mean()) * np.sqrt(np.mean(abs(h[640:]) ** 2)):
            continue
        first = z[1920:2400]
        last = z[4800:]
        if abs(np.vdot(first, last)) <= 0.11 * np.linalg.norm(first) * np.linalg.norm(last):
            continue
        levels = abs(z.reshape(528, 10) @ tones)
        bits = levels[:, 1] > levels[:, 0]
        strong = score[i, start] > 0.7
        if strong and (np.any(bits[64:88] != header[64:]) or np.sum(bits[:64] != header[:64]) > 7):
            continue
        body = bits[80:].reshape(56, 8)
        runs = body[20:50].reshape(5, 48)
        agree = int(np.sum(runs[1:] == runs[:-1]) + np.sum(body[14:20] == body[50:56]))
        if agree >= (205 if strong else 132) and 0.15 < runs.mean() < 0.85:
            yield a + int(start), bits, agree, min(1.0, score[i, start])


def _short_sync(x, rate):
    # The centre carrier leads the first high chip by about six symbols.
    # Integrate over the middle of each chip to avoid the shaped edges.
    chip = rate / 9600
    t = np.arange(len(x))
    oscillator = np.exp(2j * np.pi * 24000 / rate * t).astype("c8")

    def tone(mixer):
        return abs(ndimage.uniform_filter1d(x * mixer, round(0.65 * chip))) ** 2

    low, high = tone(oscillator), tone(oscillator.conj())
    prefix = np.r_[np.tile([1, 0], 40), np.unpackbits(np.array([0x2D, 0xD4], "u1"))]
    total = high + low
    soft = (high - low) / np.maximum(total + np.percentile(total, 20), 1e-20)
    # Fit the phase and the word jointly. A long alternating signal alone
    # should not select a later boundary.
    starts = np.arange(round(5 * chip), len(x) - round(107 * chip), max(1, round(chip / 8)))
    if not len(starts):
        return
    sample = np.rint((np.arange(105) + 0.5) * chip).astype(int)
    fits = soft[starts[:, None] + sample[:96]] @ (prefix * 2.0 - 1) / 96
    best = fits.argmax()
    at = int(starts[best])
    ix = at + sample
    bits = soft[ix] > 0
    if (
        fits[best] < 0.68
        or np.count_nonzero(bits[:80] != prefix[:80]) > 2
        or not np.array_equal(bits[80:96], prefix[80:])
    ):
        return
    level = np.median(total[ix])
    lead = x[at - round(5 * chip) : at - round(chip)]
    # Require a carrier, an end to modulation and a real falling edge.
    if (
        abs(lead.mean()) ** 2 < 0.22 * level
        or np.min(total[ix[-2:]]) < 0.2 * level
        or np.mean(total[at + round(106 * chip) : at + round(110 * chip)]) > 0.32 * level
    ):
        return
    yield _partial(
        at / rate,
        x[at : at + round(105 * chip)],
        bits,
        "Short sync FSK",
        fits[best],
        symbol_rate=9600,
        alternating_chips=80,
        tail_chips=9,
    )


def _paired_marks(x, rate):
    # The opening ends with a double mark and a double space.
    # The last visible mark has no observed partner. Do not append a zero.
    y = signal.resample_poly(x, 50000, rate) if rate != 50000 else x
    smooth = signal.oaconvolve(y, signal.firwin(65, 3800, fs=50000).astype("f4"), mode="same")
    power = ndimage.uniform_filter1d(abs(smooth) ** 2, 6)
    floor, top = np.percentile(power, [15, 90])
    if top <= 5 * floor:
        return
    spans = _edges(ndimage.binary_closing(power > floor + 0.2 * (top - floor), iterations=5))
    spans = spans[np.diff(spans).ravel() >= 12]
    if len(spans) < 2:
        return
    edges = spans.ravel()
    lengths = np.rint(np.diff(edges) / 25.6).astype(int)
    if lengths.sum() != 71 or not np.isin(lengths, [1, 2]).all():
        return
    clock = np.r_[0, lengths.cumsum()]
    unit, origin = np.polyfit(clock, edges, 1)
    error = abs(edges - (origin + unit * clock)) / unit
    if not 24.5 <= unit <= 26.5 or error.max() > 0.38:
        return
    bits = np.repeat(np.arange(len(lengths)) % 2 == 0, lengths)
    if (
        not np.array_equal(bits[:12], np.tile([1, 0], 6))
        or not np.array_equal(bits[12:16], [1, 1, 0, 0])
        or np.any(bits[16:70:2] == bits[17:70:2])
    ):
        return
    first, last = map(int, edges[[0, -1]])
    yield _partial(
        first / 50000,
        y[first:last],
        bits,
        "Paired mark OOK",
        1 - error.mean(),
        unit_us=round(float(unit * 20), 2),
        marks=len(spans),
        complete_pairs=27,
    )


def _short_bursts(iq, rate, mode, owned):
    keyed = mode == "paired-mark-ook"
    if rate < (50000 if keyed else 125000):
        return
    first, stop = owned or (0, len(iq))
    lead = max(0, first - rate // 20)
    x = iq[lead : stop + rate // 20]
    block = rate // 1000
    if len(x) < block * 12:
        return
    power = np.mean(abs(x[: len(x) // block * block].reshape(-1, block)) ** 2, axis=1)
    active = power > np.median(power) * (2.5 if keyed else 1.6)
    if not active.any():
        return
    minimum, maximum = (32, 41) if keyed else (10, 14)
    read_wave = _paired_marks if keyed else _short_sync
    for a, b in _edges(ndimage.binary_closing(active, iterations=2)):
        if not minimum <= b - a <= maximum:
            continue
        start = max(0, int(a) - 3) * block
        for dt, check, row in read_wave(x[start : (b + 4) * block], rate):
            at = lead + start + round(dt * rate)
            if first <= at < stop:
                yield at / rate, check, row


def read(iq, rate, mode, *, owned=None):
    """Read a tuned harvest window. Compare onsets in the next expected interval."""
    if mode in ("short-sync-fsk", "paired-mark-ook"):
        yield from _short_bursts(iq, rate, mode, owned)
        return
    idx = MODES.index(mode)
    target = (50000, 500000, 100000)[idx]
    if rate < target // 2 or len(iq) < rate * 0.002:
        return
    if idx == 0:
        x = signal.resample_poly(iq, target, rate) if rate != target else iq
        from airsweeper import listen_fx919

        yield from listen_fx919.read(x, _slotted(x))
        return
    find = _countdown if idx == 1 else _blocks

    def scan(a, b):
        part = iq[a:b]
        if len(part) < 0.002 * rate or (idx == 2 and len(part) < 0.0528 * rate):
            return
        x = signal.resample_poly(part, target, rate) if rate != target else part
        for at, bits, value, confidence in find(x):
            yield a + round(at * rate / target), bits, value, confidence

    first, stop = owned or (0, len(iq))
    for at, bits, value, confidence in scan(max(0, first - rate // 10), stop + rate // 10):
        if not first <= at < stop:
            continue
        left, right = (14.8, 15.2) if idx == 1 else (10.85, 12.14)
        gap = None
        for other, _, next_value, _ in scan(at + round(left * rate), at + round(right * rate)):
            if idx == 2 or next_value == (value - 1) % 16:
                gap = (other - at) / rate
                break
        if idx == 1:
            yield _partial(
                at / rate,
                iq[at : at + round(0.0016 * rate)],
                bits,
                "Countdown FSK",
                confidence,
                countdown=value,
                crc_high_passed=_countdown_check(bits),
                timing_error_ms=None if gap is None else round((gap - 15) * 1000, 3),
                tail_bits="".join(map(str, bits[86:].astype(int))),
            )
        else:
            programme = _programme(bits)
            header = {
                "sync": np.packbits(bits[64:80]).tobytes().hex().upper(),
                "length": int(np.packbits(bits[80:88])[0]),
                "header": np.packbits(bits[80:192]).tolist(),
                "preamble_errors": int(np.count_nonzero(bits[:64] != np.tile([1, 0], 32))),
            }
            if programme is not None:
                header["schedule"] = programme
            yield _partial(
                at / rate,
                iq[at : at + round(0.0528 * rate)],
                bits,
                "Weekly heating programmer" if _weekly_programme(bits) else "Repeated block FSK",
                confidence,
                candidate_length=55,
                repeat_agreement=value / 240,
                period_s=gap,
                **header,
            )
