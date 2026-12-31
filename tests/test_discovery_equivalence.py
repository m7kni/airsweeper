"""Burst folding and box selection work in slices and windows; their answers must not differ by a bit.

Each reference below is the plain form of the same search, on whole tables. Many invented inputs are put through both.
"""

from __future__ import annotations

import numpy as np
import pytest
from scipy import ndimage, stats

from airsweeper import candidates, folding


def _plain_follow(hit, column, first, interval, steps, way):
    met = np.zeros(column.size, np.int64)
    last, count = first.copy(), np.zeros(column.size)
    size = hit.shape[1]
    for k in range(1, steps + 1):
        place = np.rint(last + way * (k - count) * interval).astype(np.int64)
        inside = (place >= 0) & (place < size)
        offset = np.where(inside, hit[column, np.clip(place, 0, size - 1)], 9)
        good = offset != 9
        if not inside.any():
            break
        met += good
        last = np.where(good, place + offset, last)
        count = np.where(good, k, count)
        interval = np.where(good & (k > 1), np.abs(last - first) / np.maximum(count, 1), interval)
    return met, last, count


@pytest.mark.parametrize("way", [-1, 1])
def test_follow_matches_full_batch(way):
    rng = np.random.default_rng(6)
    columns, rows = 64, 2048
    peaks = rng.integers(1, rows - 1, (columns, 100))
    nearest = np.full((columns, rows), 9, np.int8)
    for offset in (-1, 1, 0):
        nearest[np.arange(columns)[:, None], peaks + offset] = -offset
    nearest[:, [0, -1]] = 0

    column = rng.integers(0, columns, 60_000)
    first = peaks[column, rng.integers(0, peaks.shape[1], column.size)].astype(float)
    first[::31], first[1::31] = 0, rows - 1
    interval = rng.integers(60, 3 * rows // 4, column.size) / 3
    steps = 110
    expected = _plain_follow(nearest, column, first, interval, steps, way)
    actual = folding._follow(nearest, column, first, interval, steps, way)
    for actual_field, expected_field in zip(actual, expected, strict=True):
        np.testing.assert_array_equal(actual_field, expected_field, strict=True)


@pytest.mark.parametrize("way", [-1, 1])
def test_follow_keeps_the_last_hit_at_the_map_edge(way):
    nearest = np.full((3, 13), 9, np.int8)
    nearest[0, 12] = 0  # hit at the edge after a miss
    nearest[1, 11] = 1  # correct a hit to the edge
    nearest[1:, 12] = 0  # do not count a hit when the prediction has passed the edge
    first = np.array([0.0, 5.0, 12.0, 0.0])
    last = np.array([12.0, 12.0, 12.0, 0.0])
    if way == -1:
        nearest = nearest[:, ::-1].copy()
        nearest[1, 1] = -1
        first, last = 12 - first, 12 - last
    met, ending, count = folding._follow(
        nearest, np.array([0, 1, 2, 2]), first, np.array([6.0, 6.0, 6.0, 20.0]), 5, way
    )
    np.testing.assert_array_equal(met, [1, 1, 0, 0])
    np.testing.assert_array_equal(ending, last)
    np.testing.assert_array_equal(count, [2, 1, 0, 0])


def _plain_refine(rough_s, off_s, when, where):
    span = max(float(np.ptp(when)), rough_s)
    trial = np.arange(rough_s - off_s, rough_s + off_s, 0.0002 * rough_s / span)
    best = np.zeros(trial.size)
    for channel in np.unique(where):
        mine = when[where == channel]
        if mine.size > 1:
            best += np.abs(np.exp(2j * np.pi * np.outer(1 / trial, mine)).sum(axis=1))
    return float(trial[np.argmax(best)])


@pytest.mark.parametrize("cells", [1, 97, 1 << 18])
def test_refine(monkeypatch, cells):
    monkeypatch.setattr(folding, "CELLS", cells)
    rng = np.random.default_rng(1)
    for case in range(60):
        cycle = float(rng.uniform(0.3, 2.0))
        count = [0, 1, 2][case] if case < 3 else int(rng.integers(2, 80))
        when = np.sort(rng.integers(0, 40, count) * cycle + rng.normal(0, 0.003, count))
        if case % 5 == 0:  # exact multiples, where many trials score alike
            when = np.sort(rng.integers(0, 8, count) * cycle)
        where = rng.integers(0, 6, count)
        if not count:
            continue  # neither form is asked to fit no bursts
        off = 0.01 * cycle
        when = np.asarray(when, np.float64)
        assert folding.refine(cycle, off, when, where) == _plain_refine(cycle, off, when, where)


def _plain_clean(found, nearest, rows):
    best: dict[int, tuple] = {}
    for item in sorted(found):
        best.setdefault(item[1], item)
    out = []
    for logs, column, interval, first, places in best.values():
        numbers = np.arange(np.ceil(-first / interval), (rows - 1 - first) / interval + 1e-9)
        times = first + numbers * interval

        def met(shift, times=times, column=column):
            place = np.rint(times + shift).astype(int)
            good = (place >= 0) & (place < rows)
            return good & (nearest[column, np.clip(place, 0, rows - 1)] != 9)

        on = met(0.0)
        count = int(on.sum())
        faster = any(
            min(met(j * interval / k).sum() for j in range(1, k)) > 0.6 * count
            for k in (2, 3, 5, 7)
        )
        others = [int(met(s).sum()) for s in np.arange(4.0, interval - 4.0, 1.0)]
        if faster or count < 5 or count < 1.5 * max(others, default=0) + 1:
            continue
        place = np.rint(times[on]).astype(int)
        out.append((logs, column, interval, place + nearest[column, place], places))
    return out


@pytest.mark.parametrize("cells", [1, 53, 1 << 18])
def test_clean(monkeypatch, cells):
    monkeypatch.setattr(folding, "CELLS", cells)
    monkeypatch.setattr(folding, "LEAST", 5)
    rng = np.random.default_rng(2)
    kept = rejected = 0
    for case in range(150):
        rows, columns = int(rng.integers(100, 1500)), 6
        nearest = np.full((columns, rows), 9, np.int8)
        nearest[rng.random(nearest.shape) < rng.uniform(0, 0.15)] = 0
        found = []
        for column in range(columns):
            interval = float(rng.choice([6.0, 8.0, 9.5, rng.uniform(8, rows / 4)]))
            first = float(rng.uniform(0, rows / 2))
            planted = np.rint(np.arange(first % interval, rows - 1, interval)).astype(int)
            nearest[column, planted[rng.random(planted.size) < rng.uniform(0.3, 1.0)]] = 1
            for _ in range(
                int(rng.integers(0, 3))
            ):  # equal chances: the tie goes on the next field
                found.append((float(rng.integers(-5, -2)), column, interval, first, 9))
        if case == 0:
            found = []
        ours, plain = folding._clean(found, nearest, rows), _plain_clean(found, nearest, rows)
        assert [(*t[:3], t[3].tolist(), t[4]) for t in ours] == [
            (*t[:3], t[3].tolist(), t[4]) for t in plain
        ]
        kept += len(plain)
        rejected += len({t[1] for t in found}) - len(plain)
    assert kept > 20 and rejected > 20  # both outcomes were compared


def _plain_visits(folded, burst_s, width):
    bins, columns = folded.level.shape[1:]
    low, step = folded.low, folded.step_s
    tall = max(1, round(0.8 * burst_s / step))
    scores = []
    for level in folded.level:
        mean = ndimage.uniform_filter1d(level, tall, axis=0, mode="wrap")
        mean = ndimage.uniform_filter1d(mean, width, axis=1, mode="nearest")
        middle = np.median(mean, axis=0)
        spread = 1.4826 * np.median(np.abs(mean - middle), axis=0) + 1e-3
        scores.append((mean - middle) / spread)
    both = (scores[0] + scores[1]) / np.sqrt(2)
    both[np.minimum(scores[0], scores[1]) < 2.5] = 0
    limit = float(stats.norm.isf(0.01 / both.size)) + 1.0
    out = []
    while len(out) < 1000:
        top = int(np.argmax(both))
        row, column = divmod(top, both.shape[1])
        if both[row, column] < limit:
            break
        reach = slice(max(0, column - width), column + width + 1)
        weights = np.maximum(both[row, reach] - 0.3 * both[row, column], 0)
        centre = float(np.average(np.arange(columns)[reach], weights=weights)) + low
        out.append(
            folding.Channel(
                centre, ((row - (tall - 1) / 2) % bins) * step, width, float(both[row, column])
            )
        )
        both[(np.arange(row - tall // 2, row + tall // 2 + 1)) % bins] = 0
        beside = slice(max(0, column - 4 * width), column + 4 * width + 1)
        both[(np.arange(row - tall + 1, row + tall)) % bins, beside] = 0
        flank = round(1.25 * tall)
        both[(np.arange(row - flank, row + flank + 1)) % bins, reach] = 0
        both[:, max(0, column - width // 2) : column + width // 2 + 1] = 0
    return out


def test_visits(monkeypatch):
    monkeypatch.setattr(folding, "FALSE", 0.01)
    rng = np.random.default_rng(3)
    channels = 0
    for case in range(200):
        bins, columns = int(rng.integers(12, 120)), int(rng.integers(1, 80))
        # whole numbers in few values, so that equal scores are common
        level = rng.integers(0, 3, (2, bins, columns)).astype(np.float32)
        for _ in range(int(rng.integers(0, 40))):
            row, column = rng.integers(bins), rng.integers(columns)
            level[:, row, column] = 60
            if case % 2:  # the same signal again elsewhere, and in the column beside it
                level[:, (row + bins // 2) % bins, column] = 60
                level[:, row, min(column + 1, columns - 1)] = 60
        if case == 0:
            level[:] = 0
        folded = folding.Folded(level, bins * 0.002, int(rng.integers(0, 100)))
        burst_s, width = float(rng.uniform(0.002, 0.012)), int(rng.choice([1, 2, 4]))
        plain = _plain_visits(folded, burst_s, width)
        assert folding.visits(folded, burst_s, width) == plain
        channels += len(plain)
    assert channels > 500


def test_visits_stops_at_a_thousand_channels():
    rng = np.random.default_rng(4)
    size = 1100  # each channel takes a row and a column of its own
    level = rng.integers(0, 2, (2, size, size)).astype(np.float32)
    level[:, rng.permutation(size), np.arange(size)] = 60
    folded = folding.Folded(level, size * 0.002, 0)
    plain = _plain_visits(folded, 0.002, 1)
    assert len(plain) == 1000
    assert folding.visits(folded, 0.002, 1) == plain


def _plain_best(boxes, taken, first, most):
    def touches(boxes, start, stop, low, high):
        reach = max(1.0, 0.5 * (high - low))
        return (
            (boxes[:, 1] < stop + 1)
            & (boxes[:, 2] > start - 1)
            & (boxes[:, 3] < high + reach)
            & (boxes[:, 4] > low - reach)
        )

    out = []
    boxes = boxes[np.argsort(-boxes[:, 0], kind="stable")]
    for a, b, low, high in taken:
        if not len(boxes):
            return out
        boxes = boxes[~touches(boxes, a, b, low, high)]
    while len(boxes) and len(out) < most:
        _, a, b, low, high, excess = boxes[0].tolist()
        left, right = first + int(low), first + int(-(-high // 1))
        out.append(candidates._Patch(left, right, int(a), int(b), excess, weak=True))
        boxes = boxes[~touches(boxes, a, b, low, high)]
    return out


def _boxes(rng, count, rows, columns):
    start = rng.integers(0, rows, count).astype(float)
    low = rng.integers(0, columns, count) / rng.choice(
        [1, 8]
    )  # part columns, as from the waterfall
    tall = rng.choice([1.0, 2.0, 8.0, 64.0, 3200.0], count, p=[0.3, 0.3, 0.2, 0.19, 0.01])
    wide = rng.choice([0.125, 1.0, 4.0, 32.0], count)
    score = rng.integers(1, 6, count).astype(float)  # many equal scores
    return np.stack([score, start, start + tall, low, low + wide, rng.random(count)], axis=1)


@pytest.mark.parametrize("most", [3, 2000])
def test_best(monkeypatch, most):
    monkeypatch.setattr(candidates, "MAX_SPANS", most)
    rng = np.random.default_rng(5)
    full = 0
    for case in range(300):
        rows = int(rng.choice([20, 2000, 100_000]))
        columns = int(rng.integers(2, 200))
        count = [0, 1, 2][case] if case < 3 else int(rng.integers(2, 400))
        boxes = _boxes(rng, count, rows, columns)
        taken = [
            (float(a), float(a + rng.choice([0.0, 0.5, 40.0, rows])), float(low), float(low + wide))
            for a, low, wide in zip(
                rng.uniform(-5, rows, 30),
                rng.uniform(-5, columns, 30),
                rng.choice([0.0, 0.3, 2.0, 50.0], 30),
                strict=True,
            )
        ][: int(rng.integers(0, 31)) if case % 3 else 0]
        if count > 1 and case % 4 == 0:  # an area exactly one cell from a box, in time and width
            _, a, b, low, high, _ = boxes[0].tolist()
            taken += [(b + 1, b + 2, low, high), (a - 2, a - 1, low, high)]
            taken += [(a, b, high + 1, high + 2), (a, b, low - 2, low - 1)]
        first = int(rng.integers(0, 50))
        plain = _plain_best(boxes.copy(), taken, first, most)
        assert candidates._best(boxes, taken, first) == plain
        full += len(plain) == most
    assert full > 0 or most > 400
