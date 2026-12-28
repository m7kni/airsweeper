"""Independent model readings for private search on clear harvest calls."""

import json
import math
import sqlite3
import subprocess
import time
from collections.abc import Iterable
from dataclasses import dataclass
from functools import partial
from http.client import HTTPException

import numpy as np

from airsweeper import listen_service_metrics as service_metrics
from airsweeper import telemetry
from airsweeper.listen.speech_backend import MAX_ATTEMPTS, Retries, SpeechBackend
from airsweeper.listen.speech_windows import joined, plan, validate_vad
from airsweeper.listen_cohere import MODELS, decode_batch
from airsweeper.listen_cohere import segments as timed_segments

_SCHEMA = """
CREATE TABLE IF NOT EXISTS automatic_transcripts(
 call INTEGER NOT NULL REFERENCES calls(id) ON DELETE CASCADE,
 model TEXT NOT NULL, version TEXT NOT NULL, run INTEGER NOT NULL REFERENCES runs(id),
 priority INTEGER NOT NULL, text TEXT, language TEXT, segments TEXT NOT NULL,
 quality REAL CHECK(quality BETWEEN 0 AND 1), failure TEXT, attempts INTEGER NOT NULL,
 PRIMARY KEY(call,model,version));
CREATE TRIGGER IF NOT EXISTS invalidate_automatic AFTER UPDATE ON calls
WHEN OLD.mp3 IS NOT NEW.mp3 OR OLD.encrypted<>NEW.encrypted OR OLD.seconds IS NOT NEW.seconds
 OR OLD.event_key<>NEW.event_key OR OLD.run<>NEW.run OR OLD.status IS NOT NEW.status
 OR OLD.protocol<>NEW.protocol
BEGIN DELETE FROM automatic_transcripts WHERE call=OLD.id; END;
CREATE VIEW IF NOT EXISTS automatic_search AS
 SELECT call,'automatic, may contain mistakes' || char(10) ||
 group_concat(model || ' (' || version || ') ' || text, char(10)) AS text
 FROM (SELECT a.* FROM automatic_transcripts a JOIN calls c ON c.id=a.call
       WHERE c.encrypted=0 AND a.failure IS NULL AND a.text IS NOT NULL
       ORDER BY call,priority,run DESC,model,version)
 GROUP BY call;
CREATE VIEW IF NOT EXISTS automatic_document AS
 SELECT * FROM automatic_search
 UNION ALL SELECT d.call,d.text FROM transcript_document d WHERE NOT EXISTS(
 SELECT 1 FROM automatic_transcripts a WHERE a.call=d.call AND a.text IS NOT NULL);
CREATE VIEW IF NOT EXISTS automatic_status AS
 SELECT call, 'automatic' AS status FROM automatic_transcripts WHERE failure IS NULL GROUP BY call
 UNION ALL SELECT t.call,t.status FROM call_transcripts t WHERE NOT EXISTS(
 SELECT 1 FROM automatic_transcripts a WHERE a.call=t.call AND a.failure IS NULL);
"""


@dataclass(frozen=True)
class Airband:
    endpoint: str
    model: str
    version: str
    protocols: tuple[str, ...] = ("airband-am", "military-am")
    prompt: str = ""

    def __post_init__(self):
        from airsweeper.listen_transcribe import validate_endpoint

        validate_endpoint(self.endpoint)
        if (
            not isinstance(self.prompt, str)
            or len(self.prompt) > 1024
            or not isinstance(self.protocols, (tuple, list))
            or not self.protocols
            or not all(
                isinstance(v, str) and v.strip()
                for v in (self.model, self.version, *self.protocols)
            )
        ):
            raise ValueError


@dataclass(frozen=True)
class Automatic:
    python: str
    directory: str
    version: str
    airband: Airband
    batch_size: int = 24
    ten_vad: str | None = None
    model: str = MODELS[0]
    word_timestamps: bool = False

    def __post_init__(self):
        validate_vad(self.ten_vad)
        if self.model not in MODELS or type(self.word_timestamps) is not bool:
            raise ValueError
        if type(self.batch_size) is not int or not 1 <= self.batch_size <= 32:
            raise ValueError
        if self.model == self.airband.model or not all(
            isinstance(v, str) and v.strip() for v in (self.python, self.directory, self.version)
        ):
            raise ValueError


def _atc(config, mp3):
    from airsweeper.listen_transcribe import _request

    response = (
        _request(config.endpoint, config.model, mp3, prompt=config.prompt)
        if config.prompt
        else _request(config.endpoint, config.model, mp3)
    )
    text = response["text"].strip()
    segments = []
    for s in response["segments"]:
        score = None
        if "avg_logprob" in s and "no_speech_prob" in s:
            p, quiet = float(s["avg_logprob"]), float(s["no_speech_prob"])
            if math.isfinite(p) and p <= 0 and 0 <= quiet <= 1:
                score = min(math.exp(p), 1 - quiet)
        segments.append(
            {
                "text": s["text"],
                "start": float(s["start"]),
                "end": float(s["end"]),
                "confidence": score,
            }
        )
    return _result(text, segments, response.get("language"))


def _result(text, segments, language):
    from airsweeper.listen_transcribe import _hallucination

    if language is not None and not isinstance(language, str):
        raise TypeError
    if text and _hallucination(text):
        raise ValueError
    for part in segments:
        if not isinstance(part["text"], str):
            raise TypeError
        if part["text"].strip() and part.get("complete", True) is not True:
            raise ValueError
        start, end, quality = part["start"], part["end"], part["confidence"]
        if not 0 <= start <= end < math.inf or (quality is not None and not 0 <= quality <= 1):
            raise ValueError
    segments = [s for s in segments if s["text"].strip()]
    scores = [s["confidence"] for s in segments]
    quality = min(scores) if text and scores and None not in scores else None
    return text or None, language, json.dumps(segments, allow_nan=False), quality


def _decode(config, samples, gpu):
    with gpu():
        try:
            if config.word_timestamps:
                return decode_batch(config.python, config.directory, samples, word_timestamps=True)
            return decode_batch(config.python, config.directory, samples)
        except (BlockingIOError, subprocess.TimeoutExpired, ValueError) as error:
            if len(samples) == 1:
                if isinstance(error, BlockingIOError):
                    return [None]
                return [
                    "timeout"
                    if isinstance(error, subprocess.TimeoutExpired)
                    else "invalid_response"
                ]
    middle = len(samples) // 2
    return _decode(config, samples[:middle], gpu) + _decode(config, samples[middle:], gpu)


def _batch(config, rows, gpu):
    from airsweeper.listen_transcribe import EmptyAudio, RequestFailure, _pcm, _read_mp3

    pending = []
    for row in rows:
        # A harvest call can last 30 minutes. Release earlier PCM before
        # decoding another long file, even with a large configured batch.
        if pending and sum(len(a) for _, a in pending) >= 240 * 16000:
            yield from _cohere(config, pending, gpu)
            pending.clear()
        mp3 = _read_mp3(row["mp3"])
        if isinstance(mp3, str):
            yield row, mp3
            continue
        try:
            if isinstance(config, Airband):
                yield row, _atc(config, mp3)
            else:
                audio = _pcm(mp3, 16000).astype(np.float32)
                pending.append((row, audio))
        except BlockingIOError:
            raise
        except TimeoutError, subprocess.TimeoutExpired:
            yield row, "timeout"
        except subprocess.CalledProcessError, EmptyAudio:
            yield row, "invalid_audio"
        except RequestFailure as exc:
            yield row, f"http_{exc.args[0]}"
        except HTTPException, ConnectionError:
            yield row, "http_error"
        except ValueError, TypeError, KeyError, AttributeError, OverflowError:
            yield row, "invalid_response"
    if pending:
        yield from _cohere(config, pending, gpu)


def _cohere(config, pending, gpu):
    from airsweeper.listen_transcribe import _hallucination

    plans = [plan(audio, config.ten_vad) for _, audio in pending]
    chunks = [
        audio[a:b] for (_, audio), bounds in zip(pending, plans, strict=True) for a, b in bounds
    ]
    parts = []
    for first in range(0, len(chunks), config.batch_size):
        parts.extend(_decode(config, chunks[first : first + config.batch_size], gpu))
    offset = 0
    for (row, _), bounds in zip(pending, plans, strict=True):
        count = len(bounds)
        pieces = parts[offset : offset + count]
        offset += count
        if any(p is None for p in pieces):
            yield row, None
            continue
        if failure := next((p for p in pieces if isinstance(p, str)), None):
            yield row, failure
            continue
        try:
            if any(
                p["text"].strip()
                and (p.get("complete", True) is not True or _hallucination(p["text"]))
                for p in pieces
            ):
                raise ValueError
            text, segments = joined(
                bounds,
                ((p["text"], timed_segments(p)) for p in pieces),
                words=config.word_timestamps,
            )
            yield row, _result(text, segments, "en")
        except ValueError, TypeError, KeyError, AttributeError, OverflowError:
            yield row, "invalid_response"


type _AutomaticResult = tuple[str | None, str | None, str, float | None] | str | None


@dataclass(frozen=True)
class _AutomaticBackend:
    engine: Automatic | Airband
    batch_size: int
    wait: bool

    def read(self, rows, lock):
        from airsweeper.listen_transcribe import _gpu

        gpu = partial(_gpu, lock, wait=self.wait)
        results = _batch(self.engine, rows, gpu)
        if isinstance(self.engine, Automatic):
            yield from results
            return
        # Share one turn across short requests. Release the card before writing.
        ready = []
        with gpu():
            deadline = time.monotonic() + 15
            for item in results:
                ready.append(item)
                if time.monotonic() >= deadline:
                    break
        yield from ready


def _save(db, run, row, config, result, counts):
    if result is None:
        service_metrics.transcript("deferred")
        counts["deferred"] += 1
        return
    failure = result if isinstance(result, str) else None
    text, lang, segments, quality = (None, None, "[]", None) if failure else result
    with db:
        saved = db.execute(
            """INSERT INTO automatic_transcripts
            SELECT id,?,?,?,?,?,?,?,?,?,1 FROM calls
            WHERE id=? AND event_key=? AND run=? AND mp3=? AND protocol=? AND encrypted=0
            AND status IS NOT 'failed'
            ON CONFLICT(call,model,version) DO UPDATE SET
            run=excluded.run,text=excluded.text,language=excluded.language,segments=excluded.segments,
            quality=excluded.quality,failure=excluded.failure,attempts=attempts+1
            WHERE automatic_transcripts.failure IS NOT NULL AND excluded.run>=automatic_transcripts.run
            RETURNING attempts""",
            (
                config.model,
                config.version,
                run,
                int(not isinstance(config, Airband)),
                text,
                lang,
                segments,
                quality,
                failure,
                *row,
            ),
        )
        attempts = saved.fetchone()
    status = "failed" if failure else "transcribed" if text else "empty"
    service_metrics.transcript(failure or status)
    counts[status if saved.rowcount else "superseded"] += 1
    return attempts[0] if attempts else None


def process(db, run, config, call, counts, lock, retries: Retries[tuple[str, int]]):
    """Consume the harvest writer's committed MP3s, independently for each model."""

    db.executescript(_SCHEMA)
    # A continuous harvest must not starve the second model.
    stop = db.execute("SELECT coalesce(max(id),0) FROM calls").fetchone()[0]
    for engine in (config, config.airband):
        last = 0
        backend: SpeechBackend[sqlite3.Row, Iterable[tuple[sqlite3.Row, _AutomaticResult]]] = (
            _AutomaticBackend(engine, config.batch_size, retries.watch)
        )
        sql = """ FROM calls c LEFT JOIN automatic_transcripts a
            ON a.call=c.id AND a.model=? AND a.version=?
            WHERE c.id>? AND c.id<=? AND (? IS NULL OR c.id=?) AND c.mp3 IS NOT NULL
            AND c.status IS NOT 'failed' AND c.encrypted=0
            AND (a.call IS NULL OR (a.failure IS NOT NULL AND a.run<=?
              AND (? IS NOT NULL OR (a.attempts<? AND speech_retryable(a.failure)
                AND (a.run<>? OR speech_ready(a.model,c.id))))))"""
        params = (stop, call, call, run, call, MAX_ATTEMPTS, run)
        if isinstance(engine, Airband):
            sql += " AND c.protocol IN (SELECT value FROM json_each(?))"
            params += (json.dumps(engine.protocols),)
        while True:
            rows = db.execute(
                "SELECT c.id,c.event_key,c.run,c.mp3,c.protocol" + sql + " ORDER BY c.id LIMIT ?",
                (engine.model, engine.version, last, *params, backend.batch_size),
            ).fetchall()
            if not rows:
                break
            if telemetry.enabled():
                telemetry.oldest(
                    db.execute(
                        "SELECT unixepoch(coalesce(ended,started)) FROM runs WHERE id=?",
                        (rows[0]["run"],),
                    ).fetchone()[0]
                )
            try:
                for row, result in backend.read(rows, lock):
                    # GPU results may arrive out of order. ATC can end a turn early.
                    last = max(last, row["id"])
                    attempts = _save(db, run, row, engine, result, counts)
                    if isinstance(result, str) and attempts:
                        retries.record((engine.model, row["id"]), result, attempts)
            except BlockingIOError:
                counts["deferred"] += 1
                service_metrics.transcript("deferred")
                return
    if not counts["deferred"] and not counts["failed"]:
        telemetry.oldest(None)
