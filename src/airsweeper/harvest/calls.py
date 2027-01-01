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
    samples: int = 0
    through: int = 0  # hold open across pauses inside the same file


class _RunClock:
    """Map the recording clock to a gapless WAV without counting guard samples twice."""

    def __init__(self, item):
        self.runs = [(round(a * RATE), round(b * RATE)) for a, b in item["voice_runs"]]
        self.length = sum(b - a for a, b in self.runs)
        self.samples = round(item["seconds"] * RATE)

    def offset(self, tick):
        # If the observed lengths are upper bounds, apportion the PCM by
        # duration. Round a shared boundary once, never each piece's length.
        elapsed = sum(max(0, min(tick, b) - a) for a, b in self.runs)
        return round(elapsed * self.samples / self.length)

    def pieces(self, start, stop, left, right):
        # A recording boundary wins over a round trip through the WAV
        # clock. Otherwise a fractional sample can open a hole at a join.
        first = 0 if start == self.offset(left) else round(start * self.length / self.samples)
        last = (
            self.length if stop == self.offset(right) else round(stop * self.length / self.samples)
        )
        cursor = 0
        for a, b in self.runs:
            begin = max(left, a, a + first - cursor)
            end = min(right, b, a + last - cursor)
            if begin < end:
                yield begin, end, begin > a
            cursor += b - a


def _join_runs(part, pieces):
    if "voice_runs" not in part.row:
        return
    if not pieces:
        part.row.pop("voice_runs")  # no complete clock for a partly untimed join
        return
    if not part.samples:
        part.row["voice_runs"] = []
    runs = part.row["voice_runs"]
    for start, end, continued in pieces:
        if continued and runs and round(runs[-1][1] * RATE) == start:
            runs[-1][1] = end / RATE
        else:
            runs.append([start / RATE, end / RATE])


class Calls:
    """One recording, tuning and reader. A failed scan retries from its first core."""

    def __init__(self, meta: Meta, folder: Path):
        self.meta = meta
        self.root = folder / "audio"
        self.open: dict[tuple, Part] = {}
        self.batch: list[tuple[str, dict]] = []
        self.next_sample = -1
        self.until = -1
        self.dtmf_consumed = 0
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
            clock = _RunClock(item) if item.get("voice_runs") else None
            # start and end are offsets in the file. Part boundaries and
            # the core bounds are on the recording clock, both at PCM rate.
            burst_end = onset + round(item["seconds"] * RATE)
            start = clock.offset(left) if clock else max(0, left - onset)
            end = clock.offset(right) if clock else min(right, burst_end) - onset
            if end <= start:
                continue
            self.present = True
            if key in self.open:
                previous = self.open[key]
                changed = bool(item.get("encrypted")) != bool(previous.row.get("encrypted"))
                # A late positive covering the *same* onset applies to that
                # transmission. A new call can follow with no silence at all.
                confirmed = item.get("encrypted") and onset <= previous.first
                at = next(clock.pieces(start, end, left, right))[0] if clock else onset + start
                continuous = previous.end >= at or (clock and previous.through > at)
                if not continuous or (changed and not confirmed):
                    self._close(key)
                else:
                    start = max(
                        start, clock.offset(previous.end) if clock else previous.end - onset
                    )
            link = None
            while start < end:
                if key in self.open and self.open[key].samples >= MAX_SAMPLES:
                    link = self.open[key].row["sample_offset"]
                    self._close(key)
                if key not in self.open:
                    if self.owned is False or (self.owned and onset < left and link is None):
                        break
                    stamp = onset + start
                    if clock and (start or onset < left):
                        stamp = next(clock.pieces(start, end, left, right))[0]
                    at = round(stamp * self.meta.rate_hz / RATE)
                    utc = datetime.fromisoformat(self.meta.start) + timedelta(seconds=stamp / RATE)
                    row = {**item, "sample_offset": at, "utc": utc.isoformat(), "file": ""}
                    if link is not None:
                        row["previous_part_sample"] = link
                    bounds = (onset, burst_end) if "_link_run" in item else None
                    self.open[key] = Part(stamp, stamp, row, link_bounds=bounds)
                    result.append(("calls", row))
                part = self.open[key]
                until = min(end, start + MAX_SAMPLES - part.samples)
                pieces = list(clock.pieces(start, until, left, right)) if clock else []
                _join_runs(part, pieces)
                if item.get("encrypted"):
                    part.row.update(encrypted=True, status="encrypted-skip", file="")
                else:
                    if item.get("encrypted") is False and not part.row.get("encrypted"):
                        part.row["encrypted"] = False
                    part.audio.append((self.root / item["file"], start, until - start))
                reason = item.get("privacy_evidence")
                if reason and part.row.get("encrypted") is item.get("encrypted"):
                    part.row["privacy_evidence"] = reason
                part.end = pieces[-1][1] if pieces else onset + until
                part.through = clock.runs[-1][1] if clock else part.end
                part.samples += until - start
                seconds = part.samples / RATE
                part.row.update(
                    seconds=seconds,
                    duration_s=seconds,
                    length_samples=round(seconds * self.meta.rate_hz),
                )
                start = until
        for key in list(self.open):
            if self.open[key].through < right:
                self._close(key)
        return result

    def finish(self) -> None:
        for key in list(self.open):
            self._close(key)
