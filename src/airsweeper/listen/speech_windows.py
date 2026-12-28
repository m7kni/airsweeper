"""Plan offline recognition windows from existing speech activity timings.

Run `python -m airsweeper.listen.speech_windows SAMPLE_COUNT` with a JSON list
of segments on stdin, for example [{"start": 0, "end": 23}, {"start": 26,
"end": 45}]. Only start and end in seconds are used. Output pairs are sample
indices for slicing the original 16 kHz mono audio, end excluded. No model,
recording or database is opened.
"""

import argparse
import importlib
import json
import math
import sys
from bisect import bisect_right
from collections.abc import Iterable, Mapping
from pathlib import Path

import numpy as np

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


def validate_vad(model: str | None) -> None:
    """Never fetch a missing model or silently fall back on a bad path."""
    if model is not None and (not isinstance(model, str) or not Path(model).is_file()):
        raise ValueError("missing TEN VAD model")


def _activity(samples, model):
    so = importlib.import_module("sherpa_onnx")
    config = so.VadModelConfig()
    config.sample_rate = RATE
    config.ten_vad.model = model
    config.ten_vad.window_size = hop = 256
    config.ten_vad.min_silence_duration = 0.25
    config.ten_vad.min_speech_duration = 0.1
    config.ten_vad.max_speech_duration = 30.0
    detector = so.VoiceActivityDetector(config, buffer_size_in_seconds=60)
    # Drain regularly even on half-hour calls. Only timings survive each turn.
    for first in range(0, len(samples), 64 * hop):
        part = samples[first : first + 64 * hop]
        if len(part) % hop:
            part = np.pad(part, (0, hop - len(part) % hop))
        detector.accept_waveform(part)
        if first + len(part) >= len(samples):
            detector.flush()
        while not detector.empty():
            span = detector.front
            yield {"start": span.start / RATE, "end": (span.start + len(span.samples)) / RATE}
            detector.pop()


def plan(samples, model: str | None):
    """Use TEN VAD on long calls only. Never drop unmarked audio."""
    timings = _activity(samples, model) if model and len(samples) > LIMIT else ()
    return windows(len(samples), timings)


def joined(bounds, readings, *, words=False):
    """Shift local timings to the recording and remove duplicated context words."""
    parts = []
    texts = []
    for (start, stop), (text, segments) in zip(bounds, readings, strict=True):
        offset = start / RATE
        moved = []
        for segment in segments:
            if not 0 <= segment["start"] <= segment["end"] <= (stop - start) / RATE + 0.01:
                raise ValueError("invalid segment")
            moved.append(
                {**segment, "start": offset + segment["start"], "end": offset + segment["end"]}
            )
        if words:
            if text.strip() and not moved:
                raise ValueError("missing word times")
            left = offset + (1 if start else 0)
            right = stop / RATE - (1 if stop < bounds[-1][1] else 0)
            moved = [p for p in moved if left <= (p["start"] + p["end"]) / 2 < right]
            if len(bounds) > 1:
                text = " ".join(p["text"] for p in moved)
        # Without word timings only remove an exact prefix in overlapping spans.
        if not words and parts and moved and parts[-1]["end"] > moved[0]["start"] and text.strip():
            before = parts[-1]["text"].split()
            after = moved[0]["text"].split()
            for count in range(min(len(before), len(after), 24), 0, -1):
                if before[-count:] == after[:count] and text.split()[:count] == after[:count]:
                    text = " ".join(text.split()[count:])
                    moved[0]["text"] = " ".join(after[count:])
                    if not moved[0]["text"]:
                        moved.pop(0)
                    break
        if text.strip():
            texts.append(text.strip())
        parts.extend(moved)
    return " ".join(texts), parts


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
    except (KeyError, TypeError, ValueError, OverflowError) as error:
        parser.error(
            f"Expected a non-negative sample count and valid speech timings ({type(error).__name__})"
        )
    print(json.dumps(plan))


if __name__ == "__main__":
    main()
