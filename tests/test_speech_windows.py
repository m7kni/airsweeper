"""Exercise offline window planning with invented timings and tones, never voices."""

import itertools
import json
import subprocess
import sys

import numpy as np
import pytest

from airsweeper.synth.base import fm

RATE = 16_000


def test_offline_windows_keep_each_sample_once_between_silent_joins():
    # A 28 second cut would divide the second tone. The short second pause
    # needs context from both tones, but the join must still be in the pause.
    spans = [(0, 23), (26, 47), (47.5, 68)]
    audio = np.zeros(68 * RATE, dtype=np.float32)
    for start, end in spans:
        part = audio[round(start * RATE) : round(end * RATE)]
        part[:] = fm(np.full(len(part), 600.0), RATE).real
    result = subprocess.run(
        [sys.executable, "-m", "airsweeper.listen.speech_windows", str(len(audio))],
        input=json.dumps([{"start": a, "end": b} for a, b in spans]),
        text=True,
        capture_output=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    windows = json.loads(result.stdout)
    assert windows[0][0] == 0 and windows[-1][1] == len(audio)
    assert all(0 < end - start <= 30 * RATE for start, end in windows)
    joins = []
    for (_, end), (start, _) in itertools.pairwise(windows):
        assert end - start == 2 * RATE
        joins.append((start + end) // 2)
    assert len(joins) == 2
    assert 23 * RATE < joins[0] < 26 * RATE
    assert 47 * RATE < joins[1] < 47.5 * RATE
    parts = [audio[a:b] for a, b in windows]
    np.testing.assert_array_equal(
        np.concatenate([parts[0][:-RATE], parts[1][RATE:-RATE], parts[2][RATE:]]), audio
    )


@pytest.mark.parametrize("timings", [[], [{"start": 0, "end": 59}]])
def test_no_pause_still_covers_odd_tail_with_context(timings):
    from airsweeper.listen.speech_windows import windows

    count = 58 * RATE + 1
    assert windows(count, timings) == [
        (0, 30 * RATE),
        (28 * RATE, 58 * RATE),
        (56 * RATE, count),
    ]


def test_short_calls_are_not_split():
    from airsweeper.listen.speech_windows import windows

    assert windows(0, []) == []
    assert windows(30 * RATE, [{"start": 1, "end": 3}]) == [(0, 30 * RATE)]


def test_overlapping_out_of_order_activity_has_no_false_gap():
    from airsweeper.listen.speech_windows import windows

    spans = [{"start": 24, "end": 26}, {"start": 0, "end": 31}, {"start": 20, "end": 20}]
    assert windows(31 * RATE, spans) == [(0, 30 * RATE), (28 * RATE, 31 * RATE)]


@pytest.mark.parametrize("end", [float("nan"), float("inf"), 1])
def test_invalid_activity_is_not_interpreted_as_silence(end):
    from airsweeper.listen.speech_windows import windows

    with pytest.raises(ValueError, match="timing"):
        windows(40 * RATE, [{"start": 2, "end": end}])
