"""HF weather facsimile raster reader (ITU-R M.1081 phasing).

At 120 lines/minute a scan takes half a second. The short white phasing
pulse is centred on the line boundary. USB carries black and white at
1500 and 2300 Hz respectively, relative to the dial frequency.
"""

from collections.abc import Iterator
from dataclasses import dataclass
from itertools import pairwise
from math import ceil, pi

import numpy as np
from numpy.typing import NDArray

from airsweeper.picture_rules import MOST_BYTES, MOST_EDGE, MOST_PIXELS

IOC = 576
_LINE_S = 0.5
_STOP_HZ = 450


def _max_rows(width: int) -> int:
    header = len(f"P6\n{width} {MOST_EDGE}\n255\n")
    return min(MOST_EDGE, MOST_PIXELS // width, (MOST_BYTES - header) // (3 * width))


MAX_ROWS = _max_rows(int(pi * IOC))


@dataclass(frozen=True, slots=True)
class Raster:
    """Greyscale scan lines, their offset in seconds, and whether APT stop was seen."""

    pixels: NDArray[np.uint8]
    start_s: float
    duration_s: float
    complete: bool


def _frequency(iq: NDArray[np.complexfloating], rate: int) -> NDArray[np.floating]:
    return np.angle(iq[1:] * iq[:-1].conj()) * (rate / (2 * pi))


def _phasings(iq, rate):
    # Search in ~1 ms bins, with bounded scratch space even for a long chart.
    step = round(rate / 1000)
    count = (len(iq) - 1) // step
    track = np.empty(count, dtype=np.float32)
    for left in range(0, count, 10_000):
        right = min(left + 10_000, count)
        part = _frequency(iq[left * step : right * step + 1], rate)
        track[left:right] = part.reshape(-1, step).mean(axis=1)

    for train in _phase_trains(track, step, rate):
        timing = _fit_phasing(iq, rate, track, step, train)
        if timing is not None:
            yield timing


def _phase_trains(track, step, rate):
    edges = np.flatnonzero(np.diff(track > 0, prepend=False, append=False))
    starts, stops = edges[::2], edges[1::2]
    pulses = (stops - starts) * step / rate
    possible = (pulses >= 0.020) & (pulses <= 0.030)
    train = []
    for left, right in zip(starts[possible], stops[possible], strict=True):
        white = float(np.median(track[left:right]))
        if abs(white - 400) > 180:
            continue
        if train:
            prev_left, prev_right, prev_white = train[-1]
            gap = track[prev_right:left]
            # A row of black must separate adjacent white pulses. This also
            # distinguishes phasing from the fast black/white APT start tone.
            if (
                abs((left - prev_left) * step / rate - _LINE_S) > 0.003
                or abs(white - prev_white) > 80
                or np.mean(abs(gap - (white - 800)) < 120) < 0.95
            ):
                if len(train) >= 6:
                    yield train
                train = []
        train.append((left, right, white))
    if len(train) >= 6:
        yield train


def _fit_phasing(iq, rate, track, step, train):
    white = float(np.median([level for _, _, level in train]))
    black = float(
        np.median([np.median(track[first[1] : second[0]]) for first, second in pairwise(train)])
    )
    # Resolve edges at the sample clock, not the search bin clock. Fit the
    # period as well as phase so small clock errors do not shear a long image.
    centres = []
    half = step // 2
    box = np.full(2 * half + 1, 1 / (2 * half + 1))
    for left, right, _ in train:
        begin = max(0, (left - 2) * step)
        end = (right + 2) * step + 1
        level = np.convolve(_frequency(iq[begin:end], rate), box, mode="valid")
        pulse = np.flatnonzero(level > (white + black) / 2)
        if not len(pulse):
            return None
        centres.append(begin + half + 1.5 + (pulse[0] + pulse[-1]) / 2)
    period, first = np.polyfit(np.arange(len(centres)), centres, 1)
    return float(first + len(centres) * period), float(period), black, white


def has_start(iq: NDArray[np.complexfloating], rate: int, first: int, stop: int) -> bool:
    """Look for phasing ending in the owned samples without decoding any pixels."""
    if stop <= first or iq.size < 3 * rate:
        return False
    return any(first <= timing[0] < stop for timing in _phasings(iq[: stop + rate], rate))


def read(iq: NDArray[np.complexfloating], rate: int, *, ioc: int = IOC) -> Raster | None:
    """Read the first raster from a contiguous USB capture, or return None."""
    return next(rasters(iq, rate, ioc=ioc), None)


def rasters(iq: NDArray[np.complexfloating], rate: int, *, ioc: int = IOC) -> Iterator[Raster]:
    """Read successive charts from filtered USB IQ centred 1900 Hz above the dial.

    Supply complex IQ at 8 kHz or more and select IOC 576 or 288. Each chart
    needs phasing but can be missing APT start. Without a confirmed APT stop
    only the complete scan lines that fit are returned, with ``complete=False``.
    """
    if rate < 8000 or iq.ndim != 1 or not np.iscomplexobj(iq):
        raise ValueError("weather fax needs one complex IQ channel at 8 kHz or more")
    if ioc not in (288, 576):
        raise ValueError("weather fax supports IOC 288 and 576 at 120 lines/minute")
    if len(iq) < 3 * rate:
        return
    width = int(pi * ioc)
    cursor = 0
    for timing in _phasings(iq, rate):
        if timing[0] < cursor:
            continue
        raster, resume = _raster(iq, rate, width, *timing)
        if raster is not None:
            yield raster
        if resume is None:
            return
        cursor = resume


def _raster(iq, rate, width, start, period, black, white):
    limit = _max_rows(width)
    columns = np.linspace(0, period, width + 1)
    size = round(period) - 1
    # 225 cycles per nominal scan line, on the fitted clock. A single row
    # that resembles the stop tone is not enough to end the picture.
    tone = np.exp(-2j * pi * (_STOP_HZ * _LINE_S) * np.arange(size) / period)
    rows = []
    stop_lines = 0
    resume = None
    for line in range(int((len(iq) + 1 - start) // period)):
        origin = start + line * period
        left = int(origin) - 1
        right = ceil(origin + period) + 1
        level = _frequency(iq[left:right], rate)
        strength = abs(level[:size] @ tone) / size
        stop_lines = stop_lines + 1 if strength > 0.23 * (white - black) else 0
        if stop_lines == 3:
            del rows[line - 2 :]
            # Advance over the stop evidence, not just the exported pixels.
            resume = ceil(origin + period)
            break
        if line >= limit:
            continue
        # Mean frequency over each pixel, including fractional sample edges.
        integral = np.concatenate(([0.0], np.cumsum(level, dtype=np.float64)))
        area = np.interp(origin - (left + 1) + columns, np.arange(len(integral)), integral)
        grey = (np.diff(area) * (width / period) - black) * (255 / (white - black))
        rows.append(np.rint(grey).clip(0, 255).astype(np.uint8))
    if not rows:
        return None, resume
    complete = resume is not None and line - 2 <= limit
    raster = Raster(np.stack(rows), start / rate, len(rows) * period / rate, complete)
    return raster, resume
