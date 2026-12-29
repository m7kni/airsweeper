"""Own mono PCM by core time and publish one encoded file per contiguous call."""

from __future__ import annotations

import hashlib
import os
import tempfile
import wave
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

from airsweeper import listen
from airsweeper.listen import frames
from airsweeper.listen.decoder import Call
from airsweeper.sigmf import Meta

RATE = 8000
MAX_SAMPLES = 30 * 60 * RATE


@dataclass
class Part:
    first: int
    end: int
    row: dict
    audio: list[tuple[Path, int, int]] = field(default_factory=list)
    link_bounds: tuple[int, int] | None = None


def _join_runs(part: Part, item: dict, onset: int) -> None:
    """Keep each observed run once, even when consecutive cores reuse a batch."""
    incoming = item.get("voice_runs")
    if not incoming or not part.row.get("voice_runs"):
        # A partly untimed join has no complete run clock. Keep the old
        # estimate rather than inventing boundaries for the missing part.
        part.row.pop("voice_runs", None)
        return
    # Whole runs use recording time, not the gapless PCM clock. Only the
    # maximum file length can split one item's audio across output parts.
    runs = [] if part.end == part.first else list(part.row["voice_runs"])
    cursor = onset
    limit = part.first + MAX_SAMPLES
    for start, end in incoming:
        stop = cursor + round((end - start) * RATE)
        if cursor < limit and stop > part.first:
            runs.append(
                [start + max(0, part.first - cursor) / RATE, end - max(0, stop - limit) / RATE]
            )
        cursor = stop
    # A guard and the following batch can cover the same observation.
    # Fold overlap only, not adjacent observations or a gap between them.
    merged: list[list[float]] = []
    for start, end in sorted(runs):
        if merged and start < merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    part.row["voice_runs"] = merged


class Calls:
    """One recording, tuning and reader. A failed scan retries from its first core."""

    def __init__(self, meta: Meta, folder: Path):
        self.meta = meta
        self.root = folder / "audio"
        self.open: dict[tuple, Part] = {}
        self.batch: list[tuple[str, dict]] = []
        self.next_sample = -1
        self.until = -1
        self.present = False
        # A full scan may enter an active call after a gap. On replay, only
        # starts owned by a selected core may create new rows.
        self.owned: bool | None = None

    def _tick(self, sample: int) -> int:
        return round(sample * RATE / self.meta.rate_hz)

    def _close(self, key: tuple) -> None:
        part = self.open.pop(key)
        row = part.row
        # Test each burst on the PCM clock, after all cores have contributed.
        # A clipped or extended member disqualifies the entire header run.
        if part.link_bounds is not None and part.link_bounds != (part.first, part.end):
            row.pop("_link_run", None)
        if row.get("encrypted"):
            return
        with tempfile.TemporaryDirectory(dir=self.root) as tmp:
            folder = Path(tmp)
            raw = folder / "joined.wav"
            with wave.open(str(raw), "wb") as output:
                output.setparams((1, 2, RATE, 0, "NONE", ""))
                for source, offset, length in part.audio:
                    with wave.open(str(source), "rb") as wav:
                        if (wav.getnchannels(), wav.getsampwidth(), wav.getframerate()) != (
                            1,
                            2,
                            RATE,
                        ):
                            raise ValueError("unexpected call PCM format")
                        wav.setpos(offset)
                        data = wav.readframes(length)
                        if len(data) != 2 * length:
                            raise ValueError("incomplete call PCM")
                        output.writeframesraw(data)
            segments = [frames.segment(*item) for item in part.audio]
            archive = b"".join(segments) if all(segments) else b""
            when = datetime.fromisoformat(row["utc"])
            name = listen._encode(
                folder,
                Call(raw, 0, row["seconds"], encrypted=row.get("encrypted"), frames=archive),
                when,
                row["frequency_hz"],
                row["mode"],
                "mp3",
                0,
            )
            with raw.open("rb") as f:
                token = hashlib.file_digest(f, "sha256")
            token.update(archive)
            token.update(repr((self.meta.start, key, part.first)).encode())
            target = token.hexdigest() + ".mp3"
            (folder / name).chmod(0o600)
            os.replace(folder / name, self.root / target)
            row["file"] = target

    def feed(self, batch: list[tuple[str, dict]], first: int, stop: int) -> list[tuple[str, dict]]:
        self.present = False
        left, right = self._tick(first), self._tick(stop)
        result = [
            (kind, row)
            for kind, row in batch
            if kind != "calls" and first <= row["sample_offset"] < stop
        ]
        for item in sorted((r for k, r in batch if k == "calls"), key=lambda r: r["sample_offset"]):
            key = tuple(
                item.get(k)
                for k in ("frequency_hz", "mode", "slot", "source", "destination", "code", "colour")
            )
            onset = self._tick(item["sample_offset"])
            # The start of an untimed event's window owns its metadata.
            # It is not a call onset and cannot confirm an open call.
            if item.get("encrypted") and (item.get("time_basis") == "range" or not item["seconds"]):
                if self.owned is not False and first <= item["sample_offset"] < stop:
                    self.present = True
                    result.append(("calls", {**item, "file": ""}))
                continue
            start = max(left, onset)
            burst_end = onset + round(item["seconds"] * RATE)
            end = min(right, burst_end)
            if end <= start:
                continue
            self.present = True
            if key in self.open:
                previous = self.open[key]
                changed = bool(item.get("encrypted")) != bool(previous.row.get("encrypted"))
                # A late positive covering the *same* onset applies to that
                # transmission. A new call can follow with no silence at all.
                confirmed = item.get("encrypted") and onset <= previous.first
                if previous.end < start or (changed and not confirmed):
                    self._close(key)
                else:
                    start = max(start, self.open[key].end)
            link = None
            while start < end:
                if key in self.open and start - self.open[key].first >= MAX_SAMPLES:
                    link = self.open[key].row["sample_offset"]
                    self._close(key)
                if key not in self.open:
                    if self.owned is False or (self.owned and onset < left and link is None):
                        break
                    at = round(start * self.meta.rate_hz / RATE)
                    utc = datetime.fromisoformat(self.meta.start) + timedelta(seconds=start / RATE)
                    row = {**item, "sample_offset": at, "utc": utc.isoformat(), "file": ""}
                    if link is not None:
                        row["previous_part_sample"] = link
                    bounds = (onset, burst_end) if "_link_run" in item else None
                    self.open[key] = Part(start, start, row, link_bounds=bounds)
                    result.append(("calls", row))
                part = self.open[key]
                until = min(end, part.first + MAX_SAMPLES)
                if "voice_runs" in part.row:
                    _join_runs(part, item, onset)
                if item.get("encrypted"):
                    part.row.update(encrypted=True, status="encrypted-skip", file="")
                else:
                    if item.get("encrypted") is False and not part.row.get("encrypted"):
                        part.row["encrypted"] = False
                    part.audio.append((self.root / item["file"], start - onset, until - start))
                reason = item.get("privacy_evidence")
                if reason and part.row.get("encrypted") is item.get("encrypted"):
                    part.row["privacy_evidence"] = reason
                part.end = until
                seconds = (part.end - part.first) / RATE
                part.row.update(
                    seconds=seconds,
                    duration_s=seconds,
                    length_samples=round(seconds * self.meta.rate_hz),
                )
                start = until
        for key in list(self.open):
            if self.open[key].end < right:
                self._close(key)
        return result

    def finish(self) -> None:
        for key in list(self.open):
            self._close(key)
