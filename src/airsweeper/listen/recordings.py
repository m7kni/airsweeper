"""Find SigMF pairs and map contiguous pieces to UTC and file sample offsets.

The recorder links files that it cut from one reception. Those are read as one stream.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import closing
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

from airsweeper.sigmf import DTYPES, FULL_SCALE
from airsweeper.storage import Folder

META = ".sigmf-meta"
# Readers hold a whole channel, so this bounds their memory: ten minutes at 48 kS/s. A stream that
# stops here has an edge like any recording. Reading past it would count some results twice,
# because several readers can only say that a message was somewhere in what they were given.
STREAM_SAMPLES = 28_800_000


def utc(text: str) -> datetime:
    value = datetime.fromisoformat(text)
    if value.tzinfo is None:
        raise ValueError("use an ISO date and time with Z or a UTC offset")
    return value.astimezone(UTC)


@dataclass(frozen=True)
class Cut:
    data: Path
    start: datetime
    rate: int
    centre: int
    width: int
    datatype: str
    scale: float
    first: int
    stop: int | None
    frames: tuple[int, ...]
    receiver: str = ""
    source_start: str = ""
    source_samples: int | None = None
    source_centre: int | None = None
    checksum: str | None = None
    # Read constraints do not change the identity of a completed export.
    compressed: bool = field(default=False, repr=False)
    known_end: bool = field(default=False, repr=False)
    # The names of this whole recording and of the one it continues, if either end can be joined.
    name: str = field(default="", repr=False, compare=False)
    follows: str = field(default="", repr=False, compare=False)
    # The files that continue this one, read with it as one stream.
    then: tuple[Cut, ...] = field(default=(), repr=False, compare=False)

    @property
    def files(self) -> tuple[Cut, ...]:
        """Each file of the stream, in order."""
        return (self, *self.then)

    def place(self, row: dict) -> tuple[int, int]:
        """Which of files holds a result's first sample, and where that file begins in the stream."""
        if (sample := row.get("sample_offset")) is not None:
            at = sample - self.first
        else:
            at = round((utc(row["utc"]) - self.start).total_seconds() * self.rate)
        begin = 0
        for number, cut in enumerate(self.files[:-1]):
            assert cut.stop is not None  # only a file of known length can be continued
            following = begin + cut.stop - cut.first
            if at < following:
                return number, begin
            begin = following
        return len(self.then), begin

    def recording(self) -> dict:
        return {
            "path": str(self.data.absolute()),
            "hz": self.source_centre or self.centre,
            "fs": self.rate,
            "start": self.source_start or self.start.isoformat(),
            "samples": self.source_samples,
            "seconds": self.source_samples / self.rate if self.source_samples is not None else None,
            "radio": self.receiver,
            "checksum": self.checksum,
        }

    @property
    def end(self) -> datetime:
        """When a cut of known length ends. Otherwise its start."""
        samples = self.first if self.stop is None else self.stop
        return self.start + timedelta(seconds=(samples - self.first) / self.rate)

    def covers(self, hz: int, required_width: int = 0) -> bool:
        offset = 2 * abs(hz - self.centre)
        if required_width:
            return offset + required_width <= min(self.width, self.rate)
        return offset < self.width


type HeaderStatus = Callable[[Path, bool], None]


def _index(db: sqlite3.Connection, path: Path) -> dict | list[str]:
    stamp = path.stat().st_mtime_ns
    row = db.execute(
        "SELECT value FROM cache WHERE name=? AND stamp=?", (str(path), stamp)
    ).fetchone()
    directory = path.is_dir()
    if row and (directory or json.loads(row[0]).get("_identity") == 2):
        value = json.loads(row[0])
    else:
        if directory:
            value = sorted(p.name for p in path.iterdir() if p.name.endswith(META) or p.is_dir())
        else:
            doc = json.loads(path.read_text("utf-8"))
            if (
                not isinstance(doc, dict)
                or not isinstance(doc.get("global"), dict)
                or not doc.get("captures")
                or not all(isinstance(c, dict) for c in doc["captures"])
            ):
                raise ValueError(f"invalid SigMF metadata in {path}")
            # Cache only what the reader needs. Annotations may contain messages.
            info = doc["global"]
            value = {
                k: info[k]
                for k in (
                    "core:datatype",
                    "core:sample_rate",
                    "core:num_channels",
                    "core:dataset",
                    "core:sha512",
                    "airsweeper:file",
                    "airsweeper:removed",
                    "airsweeper:radio",
                    "airsweeper:scale",
                    "airsweeper:full_scale",
                    "airsweeper:samples",
                    "airsweeper:frames",
                    "airsweeper:gaps",
                    "airsweeper:usable_hz",
                    "airsweeper:follows",
                )
                if k in info
            }
            value["_identity"] = 2
            value["captures"] = [
                {
                    k: c[k]
                    for k in ("core:datetime", "core:sample_start", "core:frequency")
                    if k in c
                }
                for c in doc["captures"]
            ]
        db.execute(
            "INSERT OR REPLACE INTO cache VALUES (?,?,?)", (str(path), stamp, json.dumps(value))
        )
    return value


def _entries(
    db: sqlite3.Connection, path: Path, seen: set[Path], report: HeaderStatus | None
) -> Iterator[dict]:
    if path in seen:
        return
    seen.add(path)
    try:
        value = _index(db, path)
    except OSError, TypeError, ValueError:
        if report is None:
            raise
        report(path, False)
        return
    if isinstance(value, dict) and not value.get("airsweeper:removed"):
        # A live header succeeds only after find has checked all its captures.
        yield dict(value, path=path)
        return
    # Folders and removed recordings have no captures to report that recovery.
    if report is not None:
        report(path, True)
    if isinstance(value, list):
        for name in value:
            child = path / name
            yield from _entries(db, child.resolve() if child.is_dir() else child, seen, report)


def sample_path(path: Path, info: dict) -> Path:
    """Resolve a listen sidecar's dataset name, including the compressed fallback."""
    name = (
        info.get("airsweeper:file")
        or info.get("core:dataset")
        or path.with_suffix(".sigmf-data").name
    )
    if Path(name).name != name or name.startswith("."):
        raise ValueError("SigMF data must be beside its metadata")
    data = path.with_name(name)
    if not data.exists() and not data.name.endswith(".zst"):
        data = data.with_name(name + ".zst")
    return data


def _cuts(info: dict, after: datetime | None, before: datetime | None) -> Iterator[Cut]:
    path = info["path"]
    data = sample_path(path, info)
    if not data.is_file():
        raise ValueError(f"missing samples for {path}")
    datatype = info["core:datatype"]
    rate = round(info["core:sample_rate"])
    scale = info.get("airsweeper:scale", 1) * (
        info.get("airsweeper:full_scale") or FULL_SCALE[datatype]
    )
    if info.get("core:num_channels", 1) != 1 or not 12000 <= rate <= 1_000_000_000 or not scale > 0:
        raise ValueError(f"unsupported SigMF settings in {path}")
    size = DTYPES[datatype].itemsize * 2
    end = info.get("airsweeper:samples")
    if end is None and not data.name.endswith(".zst"):
        end, tail = divmod(data.stat().st_size, size)
        if tail:
            raise ValueError(f"incomplete sample in {data}")
    if end is not None and (not isinstance(end, int) or end <= 0):
        raise ValueError(f"invalid sample count in {path}")
    width = info.get("airsweeper:usable_hz") or rate
    frames = tuple(info.get("airsweeper:frames", ()))
    if (
        not isinstance(width, (float, int))
        or not 0 < width <= rate
        or any(not isinstance(n, int) or n < 0 for n in frames)
    ):
        raise ValueError(f"invalid data layout in {path}")
    captures = info["captures"]
    gaps = dict(info.get("airsweeper:gaps", ()))
    clock = None
    for i, cap in enumerate(captures):
        first = int(cap.get("core:sample_start", 0))
        last = int(captures[i + 1]["core:sample_start"]) if i + 1 < len(captures) else end
        if first < 0 or (last is not None and last < first):
            raise ValueError(f"bad capture limits in {path}")
        if "core:datetime" in cap:
            clock = utc(cap["core:datetime"])
        if clock is None:
            raise ValueError(f"no recording clock in {path}")
        breaks = sorted(g for g in gaps if first < g and (last is None or g < last))
        for stop in [*breaks, last]:
            clock += timedelta(seconds=gaps.get(first, 0) / rate)
            low = (
                max(first, first + round((after - clock).total_seconds() * rate))
                if after
                else first
            )
            high = stop
            if before:
                limit = first + round((before - clock).total_seconds() * rate)
                high = min(stop, limit) if stop is not None else limit
            if high is None or low < high:
                yield Cut(
                    data.absolute(),
                    clock + timedelta(seconds=(low - first) / rate),
                    rate,
                    round(cap["core:frequency"]),
                    round(width),
                    datatype,
                    scale,
                    low,
                    high,
                    frames,
                    str(info.get("airsweeper:radio", "")),
                    captures[0]["core:datetime"],
                    end,
                    round(captures[0]["core:frequency"]),
                    info.get("core:sha512"),
                    compressed=data.name.endswith(".zst"),
                    known_end=stop is not None,
                    name=path.name.removesuffix(META) if high == end and end not in gaps else "",
                    follows=info.get("airsweeper:follows", "") if not low and 0 not in gaps else "",
                )
            if stop is not None:
                clock += timedelta(seconds=(stop - first) / rate)
                first = stop


def _streams(
    cuts: Iterable[Cut],
    wanted: Callable[[Cut], list[int]],
    channel_rate: int | None,
    unreadable: set[Cut] | None,
    held: Callable[[Sequence[Cut]], dict[Cut, object]] | None,
) -> Iterator[tuple[Cut, list[int]]]:
    """Join files that the recorder cut from one reception and that serve the same channels.

    channel_rate is what the reader holds in memory: 0 for the whole band, None to keep files apart.
    held can mark files that must not be joined to files with another mark.
    """
    ordered = list(cuts)
    following: dict[str, list[Cut]] = {}
    for cut in ordered:
        if cut.follows and channel_rate is not None:
            following.setdefault(cut.follows, []).append(cut)

    marks = held(ordered) if held and following else {}

    def after(cut: Cut) -> Cut | None:
        found = following.get(cut.name, []) if cut.name else []
        # Each RSPduo pair has a folder of its own. With copies about, stay in the same folder.
        found = [new for new in found if new.data.parent == cut.data.parent] or found
        if len(found) != 1:
            return None
        (new,) = found
        if (
            cut.stop is None
            or new.stop is None
            or marks.get(new) != marks.get(cut)
            or (new.rate, new.centre, new.width, new.receiver)
            != (cut.rate, cut.centre, cut.width, cut.receiver)
        ):
            return None
        # A larger step means a loss that the recording does not place.
        return new if abs((new.start - cut.end).total_seconds()) < 0.1 else None

    done: set[Cut] = set()
    for first in ordered:
        if first in done or not (channels := wanted(first)):
            continue
        run = [first]
        limit = STREAM_SAMPLES / (channel_rate or first.rate)
        seconds = (first.end - first.start).total_seconds()
        while (new := after(run[-1])) is not None and new not in done and new not in run:
            seconds += (new.end - new.start).total_seconds()
            if seconds > limit or wanted(new) != channels:
                break
            run.append(new)
        done.update(run)
        if len(run) > 1:
            yield replace(first, then=tuple(run[1:])), channels
            if unreadable is None or first not in unreadable:
                continue
            # One bad file must not hide its neighbours.
            unreadable.discard(first)
        for cut in run:
            yield cut, channels


def find(
    folder: Folder,
    paths: Sequence[Path],
    channels: Sequence[int],
    after: datetime | None,
    before: datetime | None,
    *,
    report: HeaderStatus | None = None,
    unreadable: set[Cut] | None = None,
    required_width: int = 0,
    minimum_width: int = 0,
    whole_band: bool = False,
    channel_rate: int | None = None,
    held: Callable[[Sequence[Cut]], dict[Cut, object]] | None = None,
) -> Iterator[tuple[Cut, list[int]]]:
    """Prefer narrow channels, or select all of a cut by any overlapping anchor.

    Give channel_rate to read linked recordings as one stream, except across a change in held.
    """
    folder.root.mkdir(parents=True, exist_ok=True)
    roots = ([folder.recordings] if folder.recordings.exists() else []) + list(paths)
    cuts = set()
    with closing(sqlite3.connect(folder.root / "listen.sqlite")) as db, db:
        db.execute(
            "CREATE TABLE IF NOT EXISTS cache(name TEXT PRIMARY KEY,stamp INTEGER,value TEXT)"
        )
        seen: set[Path] = set()
        for path in roots:
            if not path.is_dir():
                path = path.with_name(
                    path.name.removesuffix(".zst").removesuffix(".sigmf-data").removesuffix(META)
                    + META
                )
            for info in _entries(db, path.absolute(), seen, report):
                try:
                    # Commit an input only when every capture in its header is usable.
                    pieces = set(_cuts(info, after, before))
                except (OSError, KeyError, TypeError, ValueError, OverflowError) as error:
                    if report is None:
                        raise ValueError(
                            f"invalid or unsupported SigMF header in {info['path']}"
                        ) from error
                    report(info["path"], False)
                    continue
                cuts.update(pieces)
                if report is not None:
                    report(info["path"], True)
    if required_width:
        # A cut containing just the centre must not displace a usable wide recording.
        for hz in channels:
            if any(cut.covers(hz) for cut in cuts) and not any(
                cut.covers(hz, required_width) for cut in cuts
            ):
                raise ValueError(f"channel needs {required_width} Hz of usable recording bandwidth")
    if whole_band:
        # Requested frequencies select recordings, not overlapping channel cuts.
        yield from _streams(
            sorted(cuts, key=lambda c: (c.start, str(c.data), c.first)),
            lambda cut: [cut.centre] if any(cut.covers(hz) for hz in channels) else [],
            channel_rate,
            unreadable,
            held,
        )
        return
    covered: dict[int, dict[int, list[tuple[datetime, datetime]]]] = {}

    def uncovered(cut: Cut) -> list[int]:
        wanted = []
        for hz in channels:
            if (
                not cut.covers(hz, required_width)
                or 2 * abs(hz - cut.centre) + minimum_width > cut.width
            ):
                continue
            if cut.stop is not None:
                by_rate = covered.setdefault(hz, {})
                if any(
                    a <= cut.start and b >= cut.end
                    for r, periods in by_rate.items()
                    if r < cut.rate
                    for a, b in periods
                ):
                    continue
            wanted.append(hz)
        return wanted

    for stream, wanted in _streams(
        sorted(cuts, key=lambda c: (c.rate, c.start, str(c.data), c.first)),
        uncovered,
        channel_rate,
        unreadable,
        held,
    ):
        yield stream, wanted
        # Only a readable narrow cut can replace the wider recording.
        if unreadable is not None and stream in unreadable:
            continue
        for cut in stream.files:
            if cut.stop is None:
                continue
            for hz in wanted:
                periods = covered[hz].setdefault(cut.rate, [])
                if periods and periods[-1][1] >= cut.start:
                    periods[-1] = (periods[-1][0], max(cut.end, periods[-1][1]))
                else:
                    periods.append((cut.start, cut.end))
