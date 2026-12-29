"""Label speaker turns within one local conversation at a time."""

import hashlib
import importlib
import json
import sqlite3
import subprocess
from collections import deque
from functools import cached_property
from itertools import groupby
from pathlib import Path
from typing import NamedTuple

import numpy as np

from airsweeper.listen.analogue import PROFILES

_RATE = 16000
_HOP = _RATE // 2
_WINDOW = 3 * _HOP


class SpeakerTurn(NamedTuple):
    """Conversation label and half-open 16 kHz sample range. No range means the whole call."""

    call: int
    label: str | None
    method: str
    profile: str | None
    reason: str | None
    start: int | None = None
    end: int | None = None


def _clusters(vectors: list[np.ndarray], threshold: float) -> list[int | None]:
    """Merge the closest unit centroids. Return local group indices in turn order."""
    if not vectors:
        return []
    turns = np.stack(vectors).astype(float)
    turns /= np.linalg.norm(turns, axis=1, keepdims=True)
    sums = turns.copy()
    centres = turns.copy()
    groups = np.arange(len(turns))
    active = np.ones(len(turns), dtype=bool)

    # Cache just the best partner per group, not a square table for long conversations.
    partner = np.empty(len(turns), dtype=int)
    best = np.full(len(turns), -np.inf)

    def refresh(i: int) -> None:
        scores = centres @ centres[i]
        scores[~active] = scores[i] = -np.inf
        partner[i] = scores.argmax()
        best[i] = scores[partner[i]]

    for i in range(len(turns)):
        refresh(i)
    while best.max() >= threshold:
        left = int(best.argmax())
        right = partner[left]
        groups[groups == right] = left
        active[right] = False
        best[right] = -np.inf
        # Sum the original unit vectors so each turn carries equal weight.
        sums[left] += sums[right]
        centres[left] = sums[left] / np.linalg.norm(sums[left])
        changed = active & ((partner == left) | (partner == right))
        for i in np.flatnonzero(changed):
            refresh(int(i))
        scores = centres @ centres[left]
        closer = active & (scores > best)
        closer[left] = False
        partner[closer] = left
        best[closer] = scores[closer]

    # A turn between two plausible speakers is still ambiguous. A separate group
    # below the merge threshold is not, even when it has only one turn.
    labels: list[int | None] = []
    for turn, group in zip(turns, groups, strict=True):
        scores = centres @ turn
        scores[~active] = scores[group] = -np.inf
        other = scores.max()
        if other >= threshold:
            # Do not let a disputed turn count as evidence for its own assignment.
            rest = sums[group] - turn
            norm = np.linalg.norm(rest)
            if norm == 0 or (rest @ turn) / norm - other < 0.1:
                labels.append(None)
                continue
        labels.append(int(group))
    return labels


class Speakers:
    """Prefer radio sources. Compare only anonymous speech, discarding vectors after each group."""

    def __init__(
        self,
        model: str = "",
        version: str = "1",
        threshold: float = 0.55,
        *,
        ten_vad: str = "",
        enabled: bool = True,
        exclude_hz: list[int] | None = None,
        exclude_protocols: list[str] | None = None,
    ):
        if not isinstance(model, str) or not isinstance(version, str) or not version.strip():
            raise ValueError
        if isinstance(threshold, bool) or not 0.35 <= threshold <= 1:
            raise ValueError
        if not isinstance(enabled, bool) or not isinstance(ten_vad, str):
            raise TypeError
        if exclude_hz is not None and (
            not isinstance(exclude_hz, list)
            or any(type(hz) is not int or hz <= 0 for hz in exclude_hz)
        ):
            raise ValueError
        if exclude_protocols is not None and (
            not isinstance(exclude_protocols, list)
            or any(not isinstance(p, str) or not p.strip() for p in exclude_protocols)
        ):
            raise ValueError
        self.exclude_hz = set(exclude_hz or [])
        self.exclude_protocols = {p.strip().lower() for p in exclude_protocols or []}
        self.model = model if enabled else ""
        self.version = version
        self.ten_vad = ten_vad
        self.threshold = float(threshold)
        policy = json.dumps([sorted(self.exclude_hz), sorted(self.exclude_protocols)])
        self.profile = (
            json.dumps(
                [
                    model,
                    version,
                    self.threshold,
                    "turns-2",
                    ten_vad,
                    hashlib.sha256(policy.encode()).hexdigest(),
                ]
            )
            if self.model
            else "off"
        )

    @cached_property
    def extractor(self):
        so = importlib.import_module("sherpa_onnx")
        config = so.SpeakerEmbeddingExtractorConfig(model=self.model, num_threads=1, provider="cpu")
        return so.SpeakerEmbeddingExtractor(config)

    def _embed(self, samples: np.ndarray) -> np.ndarray | None:
        stream = self.extractor.create_stream()
        stream.accept_waveform(_RATE, samples)
        stream.input_finished()
        if not self.extractor.is_ready(stream):
            return None
        vector = np.asarray(self.extractor.compute(stream), dtype=float)
        norm = np.linalg.norm(vector)
        return vector if np.isfinite(norm) and norm > 0 else None

    def _cuts(self, samples: np.ndarray) -> list[int]:
        # Compare adjacent, non-overlapping windows across each possible boundary.
        # A window straddling two voices is never itself a turn for clustering.
        windows = deque(maxlen=_WINDOW // _HOP + 1)
        candidates = []
        for start in range(0, len(samples) - _WINDOW + 1, _HOP):
            vector = self._embed(samples[start : start + _WINDOW])
            windows.append(None if vector is None else vector / np.linalg.norm(vector))
            left, right = windows[0], windows[-1]
            if start >= _WINDOW and left is not None and right is not None:
                score = left @ right
                if score < self.threshold:
                    candidates.append((score, start))

        # Keep the strongest change within a window, leaving at least one full
        # window per turn. Indices are on the hop grid, not absolute time.
        blocked = set()
        cuts = []
        for _, start in sorted(candidates):
            if start not in blocked:
                cuts.append(start)
                blocked.update(range(start - _WINDOW + _HOP, start + _WINDOW, _HOP))
        return sorted(cuts)

    @cached_property
    def detector(self):
        so = importlib.import_module("sherpa_onnx")
        config = so.VadModelConfig()
        config.ten_vad.model = self.ten_vad
        config.sample_rate = _RATE
        if not Path(self.ten_vad).is_file() or not config.validate():
            raise RuntimeError("Invalid local TEN VAD model")
        return so.VoiceActivityDetector(config, buffer_size_in_seconds=90)

    def _regions(self, samples):
        detector = self.detector
        detector.reset()
        for offset in range(0, len(samples), _RATE):
            detector.accept_waveform(np.asarray(samples[offset : offset + _RATE], dtype=np.float32))
        detector.flush()
        while not detector.empty():
            segment = detector.front
            start = max(0, segment.start)
            end = min(len(samples), segment.start + len(segment.samples))
            detector.pop()
            if start < end:
                yield start, end

    def _voice(self, path: str):
        return self.measure(Path(path).read_bytes())

    def measure(self, audio: bytes):
        """Measure one clear call in memory, after the caller checks its source and policy."""
        from airsweeper.listen_transcribe import _pcm

        samples = _pcm(audio, _RATE)
        if not self.ten_vad and len(samples) < _RATE:
            return None
        # Keep offsets in the original recording, not a compressed speech clock.
        regions = self._regions(samples) if self.ten_vad else [(0, len(samples))]
        spans = []
        for first, stop in regions:
            cuts = []
            if stop - first >= 2 * _WINDOW:
                cuts = [first + cut for cut in self._cuts(samples[first:stop])]
            if not cuts and not self.ten_vad:
                return self._embed(samples)
            for start, end in zip([first, *cuts], [*cuts, stop], strict=True):
                spans.append((start, end, self._embed(samples[start:end])))
        return spans or None

    @staticmethod
    def known(mode, source):
        """Use explicit digital senders before comparing anonymous audio."""
        return mode not in PROFILES and str(source or "").strip().lower() not in {
            "",
            "0",
            "unknown",
            "none",
        }

    def segments(self, rows, radios, *, measured=None):
        """Cluster anonymous turns together, then number all sources in call order."""
        pending = []
        vectors = []
        for call, mode, source, path, status, *channel in rows:
            source = str(source or "").strip()
            if self.known(mode, source):
                pending.append((call, source, None, None, None))
                continue
            reason = None
            vector = None
            if mode.strip().lower() in self.exclude_protocols or (
                self.exclude_hz
                and (not channel or channel[0] is None or channel[0] in self.exclude_hz)
            ):
                reason = "disabled"
            elif status == "no_speech":
                reason = "no_speech"
            elif not self.model:
                reason = "disabled"
            elif measured is not None:
                vector = measured.get(call)
            elif not path:
                reason = "missing_audio"
            else:
                try:
                    vector = self._voice(path)
                except FileNotFoundError:
                    reason = "missing_audio"
                except TimeoutError, subprocess.TimeoutExpired:
                    reason = "timeout"
                except OSError:
                    reason = "unreadable_audio"
                except subprocess.CalledProcessError, ValueError:
                    reason = "invalid_audio"
            spans = vector if isinstance(vector, list) else [(None, None, vector)]
            for start, end, embedding in spans:
                failure = reason or "insufficient_audio" if embedding is None else None
                pending.append((call, None, failure, start, end))
                if embedding is not None:
                    vectors.append(embedding)

        groups = iter(_clusters(vectors, self.threshold))
        reserved = set(radios.values())
        voices = {}
        next_id = 1
        for call, source, reason, start, end in pending:
            while next_id in reserved:
                next_id += 1
            if source is not None:
                if source not in radios:
                    radios[source] = next_id
                    next_id += 1
                yield SpeakerTurn(call, f"speaker {radios[source]}", "radio", None, None)
            elif reason:
                yield SpeakerTurn(call, None, "unknown", self.profile, reason, start, end)
            elif (group := next(groups)) is None:
                yield SpeakerTurn(call, None, "unknown", self.profile, "ambiguous", start, end)
            else:
                if group not in voices:
                    voices[group] = next_id
                    next_id += 1
                yield SpeakerTurn(
                    call, f"speaker {voices[group]}", "audio", self.profile, None, start, end
                )

    def labels(self, rows, radios):
        """Keep one row per call without attributing a mixed call to any one speaker."""
        for call, turns in groupby(self.segments(rows, radios), key=lambda turn: turn.call):
            labels = {turn[:5] for turn in turns}
            if len(labels) > 1:
                yield call, None, "unknown", self.profile, "multiple_turns"
            else:
                yield labels.pop()

    def _queries(self, db):
        transcripts = "JOIN call_transcripts t ON t.call=m.call"
        status = "t.status"
        ready = stale = ""
        if db.execute("SELECT 1 FROM sqlite_schema WHERE name='automatic_status'").fetchone():
            # Match automatic_status without grouping the whole store. Even an empty
            # successful reading takes precedence over the classic transcript.
            automatic = """EXISTS (SELECT 1 FROM automatic_transcripts a
                WHERE a.call=m.call AND a.failure IS NULL)"""
            transcripts = f"LEFT {transcripts}"
            status = f"CASE WHEN {automatic} THEN 'automatic' ELSE t.status END"
            ready = f"AND (t.call IS NOT NULL OR {automatic})"
            # A first automatic batch can predate the triggers. Repair cached
            # no_speech rows during discovery, outside the write transaction.
            stale = f"OR (s.reason='no_speech' AND {automatic})"
        channel = ",c.frequency_hz" if self.exclude_hz else ""
        return (
            f"""SELECT DISTINCT m.conversation FROM conversation_members m
            {transcripts}
            LEFT JOIN transcript_speakers s ON s.call=m.call AND s.conversation=m.conversation
            JOIN calls c ON c.id=m.call AND c.encrypted=0
            WHERE m.copy_of IS NULL AND (s.call IS NULL OR
            (s.method<>'radio' AND s.profile IS NOT ?) {stale}) {ready}""",
            f"""SELECT c.id,c.protocol,c.source,c.mp3,{status}{channel} FROM conversation_members m
            JOIN calls c ON m.call=c.id {transcripts}
            WHERE m.conversation=? AND m.copy_of IS NULL AND c.encrypted=0 {ready} ORDER BY m.ordinal""",
        )

    @staticmethod
    def _radios(db, group):
        # Keep existing radio numbers even when an earlier anonymous turn gains a label.
        return {
            str(source).strip(): int(label.split()[-1])
            for source, label in db.execute(
                """SELECT c.source,s.label FROM transcript_speakers s JOIN calls c ON c.id=s.call
                WHERE s.conversation=? AND s.method='radio'""",
                tuple(group),
            )
        }

    def inspect(self, db: sqlite3.Connection, call: int) -> list[SpeakerTurn]:
        """Compute one call's turns in conversation context without writing the store."""
        group = db.execute(
            """SELECT m.conversation FROM conversation_members m
            JOIN calls c ON c.id=m.call WHERE m.call=? AND m.copy_of IS NULL AND c.encrypted=0""",
            (call,),
        ).fetchone()
        if not group:
            return []
        _, sql = self._queries(db)
        rows = db.execute(sql, tuple(group)).fetchall()
        if not any(row[0] == call for row in rows):
            return []
        radios = (
            self._radios(db, group)
            if db.execute("SELECT 1 FROM sqlite_schema WHERE name='transcript_speakers'").fetchone()
            else {}
        )
        return [turn for turn in self.segments(rows, radios) if turn.call == call]

    def update(self, db: sqlite3.Connection, run: int = 0) -> int:
        """Label missing or outdated turns after grouping, within each conversation."""
        if not db.execute(
            "SELECT 1 FROM sqlite_schema WHERE name='conversation_members'"
        ).fetchone():
            return 0
        db.execute("""CREATE TABLE IF NOT EXISTS transcript_speakers(
            conversation TEXT NOT NULL, call INTEGER PRIMARY KEY REFERENCES conversation_members(call) ON DELETE CASCADE,
            label TEXT, method TEXT NOT NULL)""")
        db.execute("""CREATE INDEX IF NOT EXISTS transcript_speakers_conversation
            ON transcript_speakers(conversation)""")
        columns = {r[1] for r in db.execute("PRAGMA table_info(transcript_speakers)")}
        for name in ("profile", "reason"):
            if name not in columns:
                db.execute(f"ALTER TABLE transcript_speakers ADD COLUMN {name} TEXT")
        db.execute("""CREATE TABLE IF NOT EXISTS speaker_watcher(
            singleton INTEGER PRIMARY KEY CHECK(singleton=1), run INTEGER NOT NULL)""")
        with db:
            if not db.execute(
                """INSERT INTO speaker_watcher VALUES(1,?)
                ON CONFLICT(singleton) DO UPDATE SET run=excluded.run
                WHERE excluded.run>=speaker_watcher.run""",
                (run,),
            ).rowcount:
                return 0
        db.execute("""CREATE TRIGGER IF NOT EXISTS drop_speaker AFTER DELETE ON call_transcripts
            BEGIN DELETE FROM transcript_speakers WHERE call=OLD.call; END""")
        db.execute("""CREATE TRIGGER IF NOT EXISTS refresh_speaker AFTER UPDATE ON call_transcripts
            BEGIN DELETE FROM transcript_speakers WHERE call=NEW.call; END""")
        if db.execute("SELECT 1 FROM sqlite_schema WHERE name='automatic_status'").fetchone():
            db.execute("""CREATE TRIGGER IF NOT EXISTS add_auto_speaker AFTER INSERT ON automatic_transcripts
                WHEN NEW.failure IS NULL
                BEGIN DELETE FROM transcript_speakers WHERE call=NEW.call AND method<>'radio'; END""")
            db.execute("""CREATE TRIGGER IF NOT EXISTS refresh_auto_speaker AFTER UPDATE ON automatic_transcripts
                BEGIN DELETE FROM transcript_speakers WHERE call IN (OLD.call,NEW.call)
                    AND (method<>'radio' OR OLD.call<>NEW.call OR NEW.failure IS NOT NULL); END""")
            db.execute("""CREATE TRIGGER IF NOT EXISTS drop_auto_speaker AFTER DELETE ON automatic_transcripts
                BEGIN DELETE FROM transcript_speakers WHERE call=OLD.call; END""")
        discovery, sql = self._queries(db)
        groups = db.execute(discovery, (self.profile,)).fetchall()
        total = 0
        for group in groups:
            rows = db.execute(sql, tuple(group)).fetchall()
            radios = self._radios(db, group)
            labels = list(self.labels(rows, radios))
            with db:
                db.execute("BEGIN IMMEDIATE")
                if db.execute("SELECT run FROM speaker_watcher").fetchone()[0] != run:
                    return total
                if rows != db.execute(sql, tuple(group)).fetchall():
                    continue
                db.executemany(
                    """INSERT INTO transcript_speakers(conversation,call,label,method,profile,reason) VALUES(?,?,?,?,?,?)
                    ON CONFLICT(call) DO UPDATE SET conversation=excluded.conversation,
                    label=excluded.label,method=excluded.method,profile=excluded.profile,reason=excluded.reason""",
                    [(group[0], *label) for label in labels],
                )
                total += len(labels)
        return total
