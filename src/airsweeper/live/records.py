"""What became of each recording that was asked for. Kept on the disk, so a restart forgets nothing.

A recording keeps the identifier it got at the start. It is the name of its first part, and the pass of every part.
"""

from __future__ import annotations

import json
import os
import re
import time
from contextlib import closing
from dataclasses import asdict, dataclass, field, fields, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from airsweeper.catalogue import Catalogue
from airsweeper.config import Config
from airsweeper.plan import BACKLOG, BYTES, LONGEST_S, parts, planned_rate
from airsweeper.sigmf import Meta, meta_path, read_meta, recording_name, sync_folder, write_meta
from airsweeper.sources.base import RadioInfo
from airsweeper.storage import Folder, lacks_room

ID = re.compile(r"[A-Za-z0-9_-]{1,120}")
RUNNING, SAVING = "running", "saving"
COMPLETE, PARTIAL, FAILED = "complete", "partial", "failed"
# The best rate and the sample size of the largest radio of each driver, for one that was not opened yet.
LARGEST = {
    "airspy": (10_000_000, 4),
    "rtlsdr": (2_400_000, 2),
    "soapy": (2_000_000, 8),
    "airspyhf": (912_000, 8),
    "hydrasdr": (10_000_000, 4),
    "ka9q": (0, 8),
    "sdrplay": (10_000_000, 4),
    "synthetic": (2_400_000, 4),
}


@dataclass(slots=True)
class Recording:
    id: str
    radio: str
    driver: str
    hz: int
    mode: str
    centre_hz: int
    rate_hz: int
    usable_hz: int
    gain: float | None
    format: str
    seconds: float  # asked for
    asked: str
    state: str = RUNNING
    reason: str = ""  # why it is not complete
    save_note: str = field(default="", kw_only=True)  # temporary status, not a stop reason
    began: str = ""
    ended: str = ""
    recorded_s: float = 0.0
    dropped: int | None = None  # None: nobody could count them
    gaps: list[list[int]] = field(default_factory=list)
    parts: list[str] = field(default_factory=list)
    full_scale: float = 0.0
    publish: bool = False
    published: list[str] = field(default_factory=list)
    rf_chain: dict[str, object] | None = None

    @property
    def part_samples(self) -> int:
        return round(LONGEST_S * self.rate_hz)

    @property
    def wanted(self) -> int:
        return round(self.seconds * self.rate_hz)

    def order(self, folder: Folder) -> dict[str, Any]:
        return {
            "id": self.id,
            "stem": str(folder.recordings / self.id),
            "seconds": self.seconds,
            "centre_hz": self.centre_hz,
            "part_bytes": self.part_samples * BYTES[self.format],
        }


def now() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds")


def label_of(radio: str) -> str:
    """Live recordings go under a label of their own: the backlog of a radio makes a plan pause."""
    return f"{radio}-live"


class Records:
    def __init__(self, folder: Folder, config: Config) -> None:
        self.folder, self.config = folder, config
        self.place = folder.root / "live"
        self.place.mkdir(parents=True, exist_ok=True)
        folder.make()
        self.known: dict[str, Recording] = {}
        self.infos: dict[str, RadioInfo] = {}  # by label, of the radios that were opened
        names = {f.name for f in fields(Recording)}
        for path in sorted(self.place.glob("*.json")):
            try:
                raw = json.loads(path.read_text("utf-8"))
                one = Recording(**{k: v for k, v in raw.items() if k in names})
            except (ValueError, TypeError, AttributeError) as error:
                print(f"live: left alone, {path.name} is damaged: {error}", flush=True)
                continue
            if one.id == path.stem and ID.fullmatch(one.id):
                self.known[one.id] = one

    def unfinished(self) -> list[Recording]:
        return [one for one in self.known.values() if one.state in (RUNNING, SAVING)]

    def newest(self, count: int) -> list[Recording]:
        return sorted(self.known.values(), key=lambda one: one.asked, reverse=True)[:count]

    def save(self, one: Recording) -> None:
        path = self.place / f"{one.id}.json"
        temporary = path.with_suffix(".tmp")
        with temporary.open("w", encoding="utf-8") as out:
            json.dump(asdict(one), out)
            out.flush()
            os.fsync(out.fileno())
        temporary.replace(path)
        sync_folder(self.place)

    def lacks_room(self, facts: dict[str, Any], seconds: float) -> str | None:
        """Why there is no room for a recording and for what a plan needs beside it."""
        mine = facts["rate_hz"] * BYTES[facts["format"]] * seconds
        return lacks_room(self.folder, self.config, mine + self._planned())

    def _planned(self) -> float:
        """Bytes that a plan may have waiting. It can use every radio at once, each at its own best rate."""
        a_second = 0
        for radio in self.config.radios:
            if info := self.infos.get(radio.label):
                a_second += planned_rate(radio, info) * BYTES[info.format]
            elif radio.driver in LARGEST:
                rate, unit = LARGEST[radio.driver]
                a_second += (radio.rate_hz or rate) * unit
        return a_second * (BACKLOG + 1) * LONGEST_S

    def begin(self, radio: str, driver: str, facts: dict[str, Any], seconds: float) -> Recording:
        names = ("hz", "mode", "centre_hz", "rate_hz", "usable_hz", "gain", "format")
        label = label_of(radio)
        while (made := recording_name(datetime.now(UTC), facts["centre_hz"], label)) in self.known:
            time.sleep(0.001)
        chosen = {name: facts[name] for name in names}
        chosen["full_scale"] = facts.get("full_scale", 0.0)
        one = Recording(made, radio, driver, seconds=seconds, asked=now(), **chosen)
        if "rfgr" in facts:
            stages = {name: facts[name] for name in ("rfgr", "ifgr") if facts[name] is not None}
            one.rf_chain = {"gains": stages, "agc": facts["ifgr"] is None}
        if driver in {"airspy", "rtlsdr", "sdrplay"}:
            power = {
                key: facts[key]
                for key in ("bias_t", "bias_t_requested", "bias_t_confirmed")
                if key in facts
            }
            if power:
                one.rf_chain = (one.rf_chain or {}) | power
        # Only recordings requested while the loader is enabled may be published.
        one.publish = bool(os.environ.get("AIRSWEEPER_LIVE_DSN_FILE"))
        self.save(one)
        self.known[one.id] = one
        return one

    def finish(self, one: Recording) -> None:
        """Hand the samples to the analysis and say how it ended. Safe to repeat after a crash at any point."""
        one.state = SAVING
        one.ended = one.ended or now()
        files = []
        for number in range(len(parts(one.seconds)) + 1):
            name = one.id if number == 0 else f"{one.id}-{number + 1}"
            raw = self.folder.recordings / f"{one.id}.{number}.live"
            data = self.folder.recordings / f"{name}.sigmf-data"
            if meta_path(self.folder.recordings, name).exists():
                files.append((name, read_meta(meta_path(self.folder.recordings, name)).samples))
                continue
            if raw.exists():
                unit = BYTES[one.format]
                with raw.open("rb+") as handle:
                    whole = os.fstat(handle.fileno()).st_size // unit * unit
                    handle.truncate(whole)
                    os.fsync(handle.fileno())
                if whole:
                    raw.replace(data)
                else:
                    raw.unlink()
            if data.exists():
                files.append((name, data.stat().st_size // BYTES[one.format]))
        sync_folder(self.folder.recordings)
        total = sum(count for _, count in files)
        if files and not one.began:  # the message about its start was lost
            first = self.folder.recordings / f"{one.id}.sigmf-data"
            at = first.stat().st_mtime - files[0][1] / one.rate_hz if first.exists() else 0
            one.began = datetime.fromtimestamp(at, UTC).isoformat() if at else one.asked
        # The catalogue may be busy. Show the actual length but do not offer parts for lookup yet.
        one.recorded_s = round(total / one.rate_hz, 3)
        if files:
            one.save_note = "Waiting for the catalogue. The service will retry automatically."
            self._queue(one, files)
            one.save_note = ""
        if total >= one.wanted:
            state, reason = COMPLETE, ""
        elif total:
            state, reason = PARTIAL, one.reason or "samples are missing at the end"
        else:
            state, reason = FAILED, one.reason or "no samples arrived"
        # Readers share one with this worker. Publish the result only after the state file is safe.
        names = [name for name, _ in files]
        self.save(replace(one, parts=names, state=state, reason=reason))
        one.parts, one.reason, one.state = names, reason, state

    def _queue(self, one: Recording, files: list[tuple[str, int]]) -> None:
        start = datetime.fromisoformat(one.began)
        known_places = one.dropped is not None and one.dropped == sum(n for _, n in one.gaps)
        begins = 0
        with closing(Catalogue(self.folder.catalogue)) as catalogue:
            for number, (name, samples) in enumerate(files):
                path = meta_path(self.folder.recordings, name)
                gaps = tuple(
                    (at - begins, count)
                    for at, count in one.gaps
                    if begins <= at < begins + samples
                )
                lost = sum(count for at, count in one.gaps if at < begins)
                at = start + timedelta(seconds=(begins + lost) / one.rate_hz)
                begins += samples
                if path.exists():
                    meta = read_meta(path)
                else:
                    dropped = sum(count for _, count in gaps) if known_places else None
                    meta = Meta(
                        name=name,
                        format=one.format,
                        full_scale=one.full_scale,
                        rate_hz=one.rate_hz,
                        centre_hz=one.centre_hz,
                        samples=samples,
                        start=at.astimezone(UTC)
                        .isoformat(timespec="milliseconds")
                        .replace("+00:00", "Z"),
                        file=f"{name}.sigmf-data",
                        radio=label_of(one.radio),
                        usable_hz=one.usable_hz,
                        gain=one.gain,
                        rf_chain=one.rf_chain,
                        dropped=one.dropped if len(files) == 1 else dropped,
                        gaps=gaps,
                        pass_name=one.id,
                        part=number,
                        synthetic=one.driver == "synthetic",
                    )
                    write_meta(self.folder.recordings, meta)
                # The analysis may have taken it already, so a row that is there stays as it is.
                if not catalogue.rows("SELECT id FROM recording WHERE name = ?", (name,)):
                    size = (self.folder.recordings / meta.file).stat().st_size
                    catalogue.add_recording(meta, size, one.driver)

    def processing(self, one: Recording) -> list[dict[str, str]]:
        """How far the analysis is with each part."""
        if one.publish:
            return [
                {"name": name, "state": "done" if name in one.published else "waiting for import"}
                for name in one.parts
            ]
        if not one.parts or not self.folder.catalogue.exists():
            return []
        marks = ",".join("?" * len(one.parts))
        with closing(Catalogue(self.folder.catalogue, readonly=True)) as catalogue:
            rows = catalogue.rows(
                f"SELECT name, state FROM recording WHERE name IN ({marks}) ORDER BY part",
                tuple(one.parts),
            )
        return [{"name": row["name"], "state": row["state"]} for row in rows]

    def left_behind(self) -> list[Path]:
        """Samples whose state file is gone or damaged. They are kept and named, not guessed at."""
        found = self.folder.recordings.glob("*.live")
        return sorted(p for p in found if p.name.split(".")[0] not in self.known)


def shown(one: Recording) -> dict[str, Any]:
    """What a client may see. Nothing about folders."""
    names = ("id", "radio", "hz", "mode", "centre_hz", "rate_hz", "seconds", "asked", "state")
    more = ("reason", "began", "ended", "recorded_s", "dropped", "parts")
    result = {name: getattr(one, name) for name in (*names, *more)}
    if result["state"] == SAVING and one.save_note:
        result["save_note"] = one.save_note
    return result
