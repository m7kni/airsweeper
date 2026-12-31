"""Preview local retention with `python -m airsweeper.loss DATA` on a quiet folder.

Use DATA for local harvest (retain the intervals) and DATA/clips/NAME as the
build-clips output for each recording. Only closed local results are evidence,
not a claim about a shared queue or backups. Keep these outputs stationary
while checking or reclaiming space. Set storage.require_loss_report = true to
gate storage.delete_oldest. Neither is on by default. A blocked oldest recording
stops reclamation. No preview is saved or trusted later.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sqlite3
import subprocess
import zlib
from compression import zstd
from contextlib import suppress
from dataclasses import asdict, dataclass, replace
from datetime import datetime
from pathlib import Path
from zipfile import BadZipFile, ZipFile

import numpy as np

from airsweeper.catalogue import start_utc
from airsweeper.harvest import bundles, decode, events, slices, store
from airsweeper.sigmf import Meta, Reader, RecordingError, known_loss, meta_path, read_meta
from airsweeper.storage import Folder, survey_path
from airsweeper.survey import Survey

# Only the documented local build-clips format, not shared harvest sets.
TILE = 256
MAX_CUT = 1 << 20

_ERRORS = (
    OSError,
    ValueError,
    KeyError,
    IndexError,
    TypeError,
    AttributeError,
    ArithmeticError,
    sqlite3.Error,
    BadZipFile,
    EOFError,
    RecordingError,
    zstd.ZstdError,
    zlib.error,
    subprocess.SubprocessError,
)


@dataclass(frozen=True)
class LossReport:
    """A passing check still means losing everything outside the saved cuts."""

    recording: int
    results: bool = False
    clips: int = 0
    spectrum: bool = False
    calls: int | None = None
    slices: int = 0
    changed_readers: tuple[str, ...] = ()
    current: bool = False

    @property
    def passed(self) -> bool:
        return bool(
            self.current
            and self.results
            and self.clips
            and self.spectrum
            and self.calls is not None
            and self.slices
            and not self.changed_readers
        )

    def __str__(self) -> str:
        checks = {
            "current source and evidence": self.current,
            "accepted local results": self.results,
            "readable clips": self.clips,
            "readable spectrum": self.spectrum,
            "readable calls": self.calls is not None,
            "slices matching the original": self.slices,
        }
        missing = [label for label, ok in checks.items() if not ok]
        if self.changed_readers:
            missing.append("changed readers: " + ", ".join(self.changed_readers))
        state = "checks passed" if self.passed else "keep, not verified: " + "; ".join(missing)
        return (
            f"Recording {self.recording}: {state}. Clips: {self.clips}, calls: "
            f"{self.calls if self.calls is not None else 'unknown'}, matching slices: {self.slices}. "
            "Removing the original loses the full-band samples. You cannot make new cuts "
            "or run new readers outside the saved ranges."
        )


def _jobs(db: sqlite3.Connection, path: Path, meta: Meta) -> tuple[bool, tuple[str, ...]]:
    key = (str(path),)
    stamp = store.input_stamp(path, meta)
    jobs = db.execute(
        """SELECT decoder, version, settings, state,
        EXISTS(SELECT 1 FROM result r WHERE (r.path,r.hz,r.width,r.decoder)=
             (w.path,w.hz,w.width,w.decoder) AND r.state IN ('found','empty'))
        AND EXISTS(SELECT 1 FROM interval_work a WHERE (a.path,a.hz,a.width,a.decoder)=
             (w.path,w.hz,w.width,w.decoder)) FROM work w WHERE path=?""",
        key,
    ).fetchall()
    accepted = bool(jobs) and db.execute(
        "SELECT stamp FROM indexed_input WHERE path=?", key
    ).fetchone() == (stamp,)
    # The input stamp is shared. A later harvest may only have rerun some readers.
    info = (path.parent / meta.file).stat()
    expected = {
        "size": info.st_size,
        "mtime": info.st_mtime_ns,
        "metadata": path.stat().st_mtime_ns,
        "started": meta.start,
        "rate": meta.rate_hz,
    }
    readers = set()
    for name, version, settings, state, found in jobs:
        options = json.loads(settings)
        if (
            state != "done"
            or not found
            or options.get("retain") is not True
            or not expected.items() <= options.items()
        ):
            accepted = False
        readers.add((name, version, options.get("build")))
    # Replays can add readers not listed in the original work queue.
    attempts = db.execute(
        """SELECT decoder,version,build,state,digest,i.cut
        FROM interval_work w LEFT JOIN intervals i ON
        (w.path,w.hz,w.width,w.first)=(i.path,i.hz,i.width,i.sample_offset)
        WHERE w.path=?""",
        key,
    ).fetchall()
    for name, version, build, state, digest, cut in attempts:
        readers.add((name, version, build))
        if (
            state not in ("found", "empty")
            or not digest
            or not cut
            or json.loads(cut)["name"] != digest
        ):
            accepted = False
    changed = set()
    for name, version, build in readers:
        try:
            if version != decode.reader_version(name) or build != decode.build(name):
                changed.add(name)
        except KeyError:
            changed.add(name)
    return accepted and bool(attempts), tuple(sorted(changed))


def _slices(db: sqlite3.Connection, path: Path, meta: Meta, root: Path) -> int:
    digest = bundles.sha(path.parent / meta.file)
    count = 0
    for hz, width, first, raw in db.execute(
        "SELECT hz,width,sample_offset,cut FROM intervals WHERE path=?", (str(path),)
    ):
        cut = json.loads(raw)
        if (
            not cut.get("sigmf")
            or cut.get("index_only")
            or "source_path" in cut
            or cut.get("source_sha256") != digest
            or (hz, width) != (cut["hz"], cut["width"])
            or first != round(cut["start"] * meta.rate_hz)
            or not 0 <= cut["start"] < cut["stop"] <= meta.seconds
        ):
            return 0
        if Path(cut["name"]).name != cut["name"] or any(
            (root / "intervals" / (cut["name"] + suffix)).is_symlink()
            for suffix in (".sigmf-meta", ".sigmf-data.zst")
        ):
            return 0
        saved = events.restore(root, cut)
        original = slices.recut(path, {**cut, "input_meta": asdict(meta)})
        if not np.array_equal(saved.iq, original.iq):
            return 0
        count += 1
    return count


def _calls(db: sqlite3.Connection, data: Path, root: Path) -> int | None:
    (recording,) = db.execute("SELECT id FROM recordings WHERE path=?", (str(data),)).fetchone()
    count = 0
    for audio, encrypted, result in db.execute(
        "SELECT mp3, encrypted, result FROM calls LEFT JOIN runs ON runs.id=calls.run WHERE recording=?",
        (recording,),
    ):
        if result != "ok" or encrypted or not audio:
            return None
        file = Path(audio)
        if file.parent != root / "audio" or file.resolve() != file or not file.is_file():
            return None
        from airsweeper.listen_transcribe import _pcm

        _pcm(file.read_bytes())
        count += 1
    return count


def _signature(path: Path) -> tuple[int, ...]:
    info = path.lstat()
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _regular(path: Path, most: int) -> Path:
    if path.resolve() != path or not path.is_file() or not 0 < path.stat().st_size <= most:
        raise ValueError("missing, linked or oversized evidence")
    return path


def _spectrum(folder: Path, root: Path, meta: Meta) -> bool:
    path = _regular(survey_path(root, meta.name), 32 << 20)
    with ZipFile(path) as archive:
        if sum(entry.file_size for entry in archive.infolist()) > 32 << 20:
            return False
    water = Survey.load(path, include_waterfall=False)
    # Compare the stored bytes, not the rounded dB values in the loaded survey.
    with np.load(path, allow_pickle=False) as survey:
        cells = survey["waterfall"]
    rows, bins = cells.shape
    index = json.loads((folder / "index.json").read_bytes())
    if (
        index["version"] != 1
        or index["tile"] != TILE
        or cells.dtype != np.uint8
        or not 0 < cells.size <= 16 << 20
        or index["levels"]
        != [
            {
                "bins": bins,
                "rows": rows,
                "bin_hz": meta.rate_hz / bins,
                "row_seconds": water.row_s,
                "planes": ["mean"],
            }
        ]
        or (index["rate_hz"], index["centre_hz"]) != (meta.rate_hz, meta.centre_hz)
        or (water.rate_hz, water.centre_hz) != (meta.rate_hz, meta.centre_hz)
        or not 0 < water.row_s <= water.seconds
        or abs(water.seconds - rows * water.row_s) > water.row_s
        or abs(water.seconds - meta.seconds) > water.row_s
    ):
        return False
    expected = {(i // TILE, j // TILE) for i in range(0, rows, TILE) for j in range(0, bins, TILE)}
    with (folder / "tiles.bin").open("rb") as tiles:
        for tile, digest in zip(index["tiles"], index["tile_digests"], strict=True):
            level, plane, i, j, offset, size, height = tile
            if level or plane != "mean" or (i, j) not in expected or not 0 < size <= 1 << 20:
                return False
            expected.remove((i, j))
            tiles.seek(offset)
            part = cells[i * TILE : (i + 1) * TILE, j * TILE : (j + 1) * TILE]
            packed = tiles.read(size)
            if (
                len(packed) != size
                or len(part) != height
                or hashlib.sha256(packed).hexdigest()[:32] != digest
                or zlib.decompress(packed) != part.tobytes()
            ):
                return False
    return not expected


def _clip(reader: Reader, row: sqlite3.Row, data: Path) -> bool:
    meta = reader.meta
    first, size = row["source_first"], row["source_samples"]
    if (
        not 0 < size <= min(meta.rate_hz, MAX_CUT)
        or not 0 <= first <= meta.samples - size
        or any(first < at < first + size for at, _ in meta.gaps)
        or row["partly_silent"]
        or row["samples"] != size
        or row["bytes"] != data.stat().st_size
        or row["flat_width_hz"] != (meta.usable_hz or meta.rate_hz)
        or row["centre_hz"] != meta.centre_hz
        or row["rate_hz"] != meta.rate_hz
        or datetime.fromisoformat(row["start_utc"]) != meta.utc_at(first)
    ):
        return False
    # build-clips stores CI16 even for imported unsigned and floating-point samples.
    values = reader.raw(first, size)
    scale = meta.scale
    if meta.format == "cu8":
        values = values.astype(np.int16) * 2 - 255
        scale *= 2
    elif meta.format in {"cf32_le", "cf32_be", "ci32_le"}:
        if not np.isfinite(values).all():
            return False
        values = np.rint(np.clip(values.astype(float) / (meta.full_scale * scale), -1, 1) * 32767)
        scale = 32767 / meta.full_scale
    packed = data.read_bytes()
    return (
        row["scale"] == scale
        and zstd.get_frame_info(packed).decompressed_size == 4 * size
        and zstd.get_frame_size(packed) == len(packed)
        and zstd.decompress(packed) == values.astype("<i2").tobytes()
    )


def _media(root: Path, meta: Meta) -> tuple[int, bool]:
    # Only one local sealed set is unambiguous. Never follow a path from the manifest.
    parent = root / "clips" / meta.name
    if parent.resolve() != parent:
        return 0, False
    (plan,) = parent.iterdir()
    if plan.is_symlink():
        return 0, False
    (ordinal,) = plan.iterdir()
    if ordinal.is_symlink():
        return 0, False
    (folder,) = ordinal.iterdir()
    if (ordinal.name, folder.name) != ("1", "1") or not re.fullmatch("[0-9a-f]{64}", plan.name):
        return 0, False
    manifest = json.loads(_regular(folder / "manifest.json", 16 << 20).read_bytes())["files"]

    def checked(name: str, most: int) -> Path:
        path = _regular(folder / name, most)
        if bundles.sha(path) != manifest.pop(name):
            raise ValueError("sealed file changed")
        return path

    index = checked("clips.db", 4 << 30)
    checked("spectrum/index.json", 16 << 20)
    checked("spectrum/tiles.bin", 1 << 40)
    spectrum = _spectrum(folder / "spectrum", root, meta)
    with (
        bundles.immutable(index, journal_error=ValueError) as db,
        Reader(root / "recordings", meta) as reader,
    ):
        db.execute("PRAGMA trusted_schema=OFF")
        info = {k: json.loads(v) for k, v in db.execute("SELECT key,value FROM info")}
        if (
            (info["plan"], info["ordinal"], info["attempt"]) != (plan.name, 1, 1)
            or datetime.fromisoformat(info["source_start"]) != datetime.fromisoformat(meta.start)
            or info["source_rate_hz"] != meta.rate_hz
            or info["source_centre_hz"] != meta.centre_hz
            or info["source_samples"] != meta.samples
            or db.execute("SELECT 1 FROM skipped").fetchone()
        ):
            return 0, False
        db.row_factory = sqlite3.Row
        count = 0
        for row in db.execute("SELECT * FROM clip"):
            key = row["key"]
            if not re.fullmatch("[0-9a-f]{64}", key):
                return 0, spectrum
            name = f"clips/{key}.sigmf-data.zst"
            checked(f"clips/{key}.sigmf-meta", 1 << 20)
            if row["sha256"] != manifest[name] or not _clip(reader, row, checked(name, 8 << 20)):
                return 0, spectrum
            count += 1
    if manifest:
        return 0, False
    return count, spectrum


def report(folder: Folder, catalogue: sqlite3.Connection, recording: int) -> LossReport:
    """Check one local recording afresh. Missing or unsupported evidence never passes."""
    result = LossReport(recording)
    try:
        row = catalogue.execute(
            """SELECT name,start,centre_hz,rate_hz,seconds,bytes,state,error,
            errors,not_examined FROM recording LEFT JOIN analysis ON recording.id=analysis.recording
            WHERE recording.id=?""",
            (recording,),
        ).fetchone()
        name, start, centre, rate, seconds, size, state, error, errors, skipped = row
        root = folder.root.resolve()
        if not name or name.startswith(".") or Path(name).name != name or "\\" in name:
            return result
        path = _regular(meta_path(root / "recordings", name), 1 << 20)
        data = _regular(path.parent / f"{name}.sigmf-data.zst", size)
        signature = (bundles.sha(path), _signature(data))
        meta = read_meta(path)
        known_loss(meta)
        if (
            meta.file != data.name
            or meta.removed
            or not meta.frames
            or not 0 < meta.seconds <= 1 << 16
            or meta.rate_hz > 1 << 24
            or not 0 <= meta.usable_hz <= meta.rate_hz
            or meta.centre_hz > 1 << 53
            or not 1e-20 <= meta.full_scale * meta.scale <= 1e20
            or meta.scale <= 0
            or datetime.fromisoformat(meta.start).utcoffset() is None
        ):
            return result
        if (start_utc(start), centre, rate, seconds, size) != (
            start_utc(meta.start),
            meta.centre_hz,
            meta.rate_hz,
            meta.seconds,
            data.stat().st_size,
        ):
            return result
        database = root / "harvest.db"
        if database.resolve() != database or (root / "intervals").is_symlink():
            return result
        with suppress(*_ERRORS):
            clips, spectrum = _media(root, meta)
            result = replace(result, clips=clips, spectrum=spectrum)
        stamp = _signature(database)
        with bundles.immutable(database, journal_error=ValueError) as db:
            db.execute("PRAGMA trusted_schema=OFF")
            accepted, changed = _jobs(db, path, meta)
            result = replace(
                result,
                results=accepted
                and state == "done"
                and error is None
                and skipped == 0
                and json.loads(errors) == [],
                changed_readers=changed,
            )
            with suppress(*_ERRORS):
                result = replace(result, calls=_calls(db, data, root))
            with suppress(*_ERRORS):
                result = replace(result, slices=_slices(db, path, meta, root))
        with bundles.immutable(database, journal_error=ValueError):
            return replace(
                result,
                current=_signature(database) == stamp
                and signature == (bundles.sha(path), _signature(data)),
            )
    except _ERRORS:
        return result


def main() -> int:
    """Print local previews without creating a catalogue or SQLite journals."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("data", type=Path)
    folder = Folder(parser.parse_args().data.resolve())
    passed = True
    try:
        with bundles.immutable(folder.catalogue, journal_error=ValueError) as db:
            db.execute("PRAGMA trusted_schema=OFF")
            for (ident,) in db.execute(
                "SELECT id FROM recording WHERE state!='removed' ORDER BY id"
            ):
                result = report(folder, db, ident)
                print(result)
                passed &= result.passed
    except _ERRORS:
        parser.error("need a readable, closed catalogue")
    return int(not passed)


if __name__ == "__main__":
    raise SystemExit(main())
