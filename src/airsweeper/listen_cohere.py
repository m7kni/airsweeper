"""Offline English calls with a local GPU decoder and independent CPU verification."""

import json
import subprocess
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path

import numpy as np
from scipy.signal import resample_poly

from airsweeper import diagnostics
from airsweeper.listen.speech_windows import LIMIT, joined, plan, validate_vad
from airsweeper.listen_parakeet import Parakeet

MODELS = ("cohere-transcribe-2", "cohere-transcribe-2-nano")


def segments(part):
    """Use native CTC word times where requested. Never infer individual word scores."""
    if "words" not in part:
        return [part]
    return [{**word, "confidence": part["confidence"]} for word in part["words"]]


@dataclass(frozen=True)
class Cohere:
    python: str
    directory: str
    version: str
    parakeet: str
    verifier_version: str
    minimum: float | None = None
    batch_size: int = 16
    ten_vad: str | None = None
    model: str = MODELS[0]
    word_timestamps: bool = False
    verifier = "parakeet-tdt"

    def __post_init__(self):
        validate_vad(self.ten_vad)
        if self.model not in MODELS or type(self.word_timestamps) is not bool:
            raise ValueError
        if not all(
            isinstance(x, str) and x.strip()
            for x in (
                self.python,
                self.directory,
                self.version,
                self.parakeet,
                self.verifier_version,
            )
        ):
            raise ValueError
        if type(self.batch_size) is not int or not 1 <= self.batch_size <= 32:
            raise ValueError
        if self.minimum is not None and (
            isinstance(self.minimum, bool) or not 0 < self.minimum <= 1
        ):
            raise ValueError

    @cached_property
    def second(self):
        return Parakeet(self.parakeet, self.verifier_version)

    def decode(self, samples):
        return decode_batch(
            self.python, self.directory, samples, word_timestamps=self.word_timestamps
        )

    def decide(self, audio, first, repeat, verifier):
        from airsweeper.listen_transcribe import _hallucination, _plausible, _words

        segment = dict(first)
        text = segment["text"]
        words = _words(text)
        start, end = segment["start"], segment["end"]
        scores = [first["confidence"], repeat["confidence"]]
        if (
            not all(0 <= x <= 1 for x in scores)
            or not 0 <= start <= end <= len(audio) / 8000 + 0.01
        ):
            raise ValueError
        trust = min(scores)
        segment["confidence"] = trust
        if any(
            part.get("complete", True) is not True or _hallucination(part["text"])
            for part in (first, repeat)
        ):
            return "speech_not_understood", None, None, "[]", 0.0
        if words != _words(verifier):
            segment["verifier_text"] = verifier
            return "uncertain", None, "en", json.dumps([segment]), 0.0
        if (
            self.minimum is None
            or trust < self.minimum
            or start >= end
            or len(words) < 2
            or words != _words(repeat["text"])
            or not _plausible(text, start, end, audio)
        ):
            return "speech_not_understood", None, None, "[]", 0.0
        return "transcribed", text, "en", json.dumps(segments(segment)), trust

    def read(self, rows, lock):
        from airsweeper.listen_transcribe import _decoded, _heard, _read_mp3

        pending = []
        for row in rows:
            mp3 = _read_mp3(row["mp3"])
            if isinstance(mp3, str):
                yield row, mp3
                continue
            try:
                samples, audio = _decoded(mp3)
            except subprocess.CalledProcessError, ValueError:
                yield row, "invalid_audio"
                continue
            except subprocess.TimeoutExpired:
                yield row, "timeout"
                continue
            if not _heard(audio):
                yield row, ("no_speech", None, None, "[]", 0.0)
            elif len(samples) > LIMIT:
                yield row, self._long(row, audio, samples, lock)
            else:
                pending.append((row, audio, samples))
        if not pending:
            return
        yield from self._batch(pending, lock)

    def _long(self, row, audio, samples, lock):
        bounds = plan(samples, self.ten_vad)
        readings = []
        scores = []
        for i in range(0, len(bounds), self.batch_size):
            pending = [
                (row, audio[a // 2 : b // 2], samples[a:b])
                for a, b in bounds[i : i + self.batch_size]
            ]
            for _, result in self._batch(pending, lock):
                if result is None or isinstance(result, str):
                    return result
                if result[0] != "transcribed":
                    return "speech_not_understood", None, None, "[]", 0.0
                readings.append((result[1], json.loads(result[3])))
                scores.append(result[4])
        text, parts = joined(bounds, readings, words=self.word_timestamps)
        if not text:
            return "speech_not_understood", None, None, "[]", 0.0
        return "transcribed", text, "en", json.dumps(parts), min(scores)

    def _batch(self, pending, lock):
        from airsweeper.listen_transcribe import _gpu

        samples = [x for _, _, x in pending]
        repeats = [np.pad(resample_poly(x, 97, 100), (1600, 1600)) for x in samples]
        # Resource contention before starting the worker defers the queue. Once
        # started, isolate a recording that breaks a batch from healthy neighbours.
        results = None
        failure = None
        with _gpu(lock):
            try:
                results = self.decode(samples + repeats)
            except BlockingIOError:
                failure = None
            except subprocess.TimeoutExpired:
                failure = "timeout"
            except ValueError, TypeError:
                failure = "invalid_response"
        if results is None:
            if len(pending) == 1:
                yield pending[0][0], failure
            else:
                mid = len(pending) // 2
                yield from self._batch(pending[:mid], lock)
                yield from self._batch(pending[mid:], lock)
            return
        for i, (row, audio, x) in enumerate(pending):
            try:
                verifier = self.second._decode(x).text.strip()
                yield row, self.decide(audio, results[i], results[i + len(samples)], verifier)
            except ValueError, KeyError, TypeError, OverflowError, AttributeError:
                yield row, "invalid_response"


def decode_batch(python, directory, samples, microbatch=6, *, word_timestamps=False):
    """Run a single offline worker for an ordered list of mono 16 kHz clips."""
    payload = (json.dumps(list(map(len, samples))) + "\n").encode() + np.concatenate(
        samples
    ).astype("<f4").tobytes()
    result = diagnostics.run_program(
        [
            python,
            "-I",
            str(Path(__file__).with_name("cohere_batch.py")),
            directory,
            str(microbatch),
            *(["--word-timestamps"] if word_timestamps else []),
        ],
        input=payload,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        check=False,
        timeout=240,
    )
    if result.returncode == 75:
        raise BlockingIOError
    if result.returncode == 65:
        raise ValueError
    result.check_returncode()
    rows = json.loads(result.stdout)
    if not isinstance(rows, list) or len(rows) != len(samples):
        raise ValueError
    return rows
