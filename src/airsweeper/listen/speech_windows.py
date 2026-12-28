"""Plan offline recognition windows from existing speech activity timings.

Run `python -m airsweeper.listen.speech_windows SAMPLE_COUNT` with a JSON list
of segments on stdin, for example [{"start": 0, "end": 23}, {"start": 26,
"end": 45}]. Only start and end in seconds are used. Output pairs are sample
indices for slicing the original 16 kHz mono audio, end excluded. No model,
recording or database is opened.
"""

import argparse
import json
import math
import sys
from bisect import bisect_right
from collections.abc import Iterable, Mapping

RATE = 16_000
LIMIT = 30 * RATE
CONTEXT = RATE  # One second either side of a join.


def _pauses(count: int, timings: Iterable[Mapping[str, float]]) -> list[tuple[int, int]]:
    spans = []
    for timing in timings:
        start, end = timing["start"], timing["end"]
        if not 0 <= start <= end or not math.isfinite(end):
            raise ValueError("Invalid speech timing")
        first, stop = round(start * RATE), round(end * RATE)
        if first < min(stop, count):
            spans.append((first, stop))

    # Only a gap between two detected spans is evidence of a pause. Do not
    # infer silence before the first or after the last reported activity.
    pauses = []
    heard_until = None
    for first, stop in sorted(spans):
        if heard_until is not None and first > heard_until:
            pauses.append((heard_until, first))
        heard_until = max(heard_until or 0, stop)
    return pauses


def windows(count: int, timings: Iterable[Mapping[str, float]]) -> list[tuple[int, int]]:
    """Cover count samples in windows of at most 30 seconds with 2 seconds shared.

    Keep the first second of each overlap with the earlier window and the
    second with the later one. Prefer the latest pause that fits, placing
    that handover at its centre when possible. With no usable pause, take a
    full window. Timings are hints only: even unmarked audio is retained.
    """
    if count < 0:
        raise ValueError("Negative sample count")
    pauses = _pauses(count, timings)
    starts = [start for start, _ in pauses]
    result = []
    first = 0
    while count - first > LIMIT:
        join = first + LIMIT - CONTEXT
        index = bisect_right(starts, join) - 1
        if index >= 0:
            left, right = pauses[index]
            centre = (left + right) // 2
            # Never let the new overlap run into the preceding overlap.
            if centre >= first + 3 * CONTEXT:
                join = min(join, centre)
        result.append((first, join + CONTEXT))
        first = join - CONTEXT
    if first < count:
        result.append((first, count))
    return result


def main() -> None:
    """Read segment timings and print the plan without echoing the input."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("sample_count", type=int)
    args = parser.parse_args()
    try:
        timings = json.load(sys.stdin)
        if not isinstance(timings, list):
            raise TypeError("Expected a list of timings")
        plan = windows(args.sample_count, timings)
    except KeyError, TypeError, ValueError, OverflowError:
        parser.error("Expected a non-negative sample count and valid speech timings")
    print(json.dumps(plan))


if __name__ == "__main__":
    main()
