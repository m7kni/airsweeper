"""The analyser must not need whole burst maps of labels and temporary masks."""

import tracemalloc
from dataclasses import replace
from pathlib import Path

import numpy as np
from scipy import ndimage

from airsweeper import candidates
from airsweeper.survey import Survey, make_survey
from tests.helpers import record


def _survey(tmp_path: Path, rows: int) -> Survey:
    _, reader = record(tmp_path, [], seconds=0.5, rate_hz=1_200_000)
    with reader:
        made = make_survey(reader)
    assert made.bursts is not None
    cells = np.resize(made.bursts, (rows, made.burst_freqs.size))
    return replace(made, bursts=cells, seconds=rows * made.burst_row_s)


def test_burst_map_workspace(tmp_path: Path) -> None:
    survey = _survey(tmp_path, 16_384)
    cells = survey.bursts
    assert cells is not None
    # One uninterrupted signal, even as more rows of noise arrive.
    cells[:, 100] = 80
    skip = np.zeros(cells.shape[1], bool)
    tracemalloc.start()
    try:
        moments = candidates._broadband(survey)
        patches = candidates._patches(survey, skip, moments)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert peak < cells.nbytes, "workspace reached the size of a whole burst map"
    assert any(p.start == 0 and p.stop == len(cells) and p.low <= 100 < p.high for p in patches)


def test_connected_bursts_match_whole_map(tmp_path: Path) -> None:
    survey = _survey(tmp_path, 3101)
    cells = survey.bursts
    assert cells is not None
    cells.fill(20)
    # Two weak branches meet late via diagonals. Only their last cell is strong.
    cells[:2048, 60] = 29
    cells[40:2048, 62] = 29
    cells[2048:, 61] = 29
    cells[-1, 61] = 70
    cells[50:77, 90] = 90
    # A split, rejoin and a skipped column. Vary the powers to expose rounding.
    cells[:, 110:117] = np.random.default_rng(5).integers(40, 100, (len(cells), 7))
    cells[80:2500, 112] = 20
    skip = np.zeros(cells.shape[1], bool)
    skip[114] = True
    labels, count = ndimage.label((cells > 28) & ~skip, np.ones((3, 3)))
    expected = []
    for label in range(1, count + 1):
        rows, columns = np.nonzero(labels == label)
        low, high = int(columns.min()), int(columns.max()) + 1
        start, stop = int(rows.min()), int(rows.max()) + 1
        power = 10.0 ** ((cells[rows, columns].astype(float) - 20) / 20) - 1.0
        profile = np.bincount(columns - low, weights=power)
        expected.append(
            (low, high, start, stop, float(profile.sum()) / ((high - low) * (stop - start)))
        )
    actual = candidates._patches(survey, skip, [])
    assert [(p.low, p.high, p.start, p.stop, p.power) for p in actual] == expected
