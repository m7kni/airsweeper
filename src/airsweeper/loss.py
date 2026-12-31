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
import json
import sqlite3
import subprocess
import zlib
from compression import zstd
from contextlib import suppress
from dataclasses import asdict, dataclass, replace
from pathlib import Path

import numpy as np

from airsweeper.catalogue import start_utc
from airsweeper.harvest import bundles, decode, events, slices, store
from airsweeper.sigmf import Meta, RecordingError, meta_path, read_meta
from airsweeper.storage import Folder
from airsweeper.viewer.errors import Problem
from airsweeper.viewer.media.survey_source import MAX_CUT, TILE, Archive, Waterfall
from airsweeper.viewer.refresh import media

_ERRORS = (
    OSError,
    ValueError,
    KeyError,
    IndexError,
    TypeError,
    AttributeError,
    ArithmeticError,
    sqlite3.Error,
    Problem,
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


def _step() -> None:
    pass


def _spectrum(folder: Path, source: Archive) -> bool:
    water = Waterfall.open(source.root, source.name, _step)
    index = json.loads((folder / "index.json").read_bytes())
    if (
        index["tile"] != TILE
        or index["levels"] != [water.level()]
        or (water.rate, water.centre) != (source.rate, source.centre)
        or abs(water.seconds - source.samples / source.rate) > water.row_seconds
    ):
        return False
    rows, bins = water.cells.shape
    expected = {(i // TILE, j // TILE) for i in range(0, rows, TILE) for j in range(0, bins, TILE)}
    with (folder / "tiles.bin").open("rb") as tiles:
        for level, plane, i, j, offset, size, _ in index["tiles"]:
            if level or plane != "mean" or (i, j) not in expected:
                return False
            expected.remove((i, j))
            tiles.seek(offset)
            cells = water.cells[i * TILE : (i + 1) * TILE, j * TILE : (j + 1) * TILE]
            if zlib.decompress(tiles.read(size)) != cells.tobytes():
                return False
    return not expected


def _media(source: Archive) -> tuple[int, bool]:
    root = source.root / "clips" / source.name
    if root.resolve() != root:
        return 0, False
    (seal,) = media._walk(root, _step).values()
    contents = media._read(root, replace(seal, sealed=0), None, _step)
    if isinstance(contents, str) or contents.skips:
        return 0, False
    info = contents.info
    if (info["start"], info["rate_hz"], info["centre_hz"], info["samples"]) != (
        source.start,
        source.rate,
        source.centre,
        source.samples,
    ):
        return 0, False
    folder = root.joinpath(*seal.folder)
    spectrum = _spectrum(folder / "spectrum", source)
    for clip in contents.clips:
        first, size = clip["first"], clip["samples"]
        if (
            clip["state"] != "available"
            or size > MAX_CUT
            or first + size > source.samples
            or (clip["centre_hz"], clip["rate_hz"], clip["stored"], clip["start"], clip["scale"])
            != (source.centre, source.rate, size, source.utc_at(first), source.scale)
        ):
            return 0, spectrum
        data = folder / "clips" / (clip["key"] + ".sigmf-data.zst")
        if zstd.decompress(data.read_bytes()) != b"".join(
            source.blocks(first, first + size, _step)
        ):
            return 0, spectrum
    return len(contents.clips), spectrum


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
        source = Archive.open(root, name, _step)
        path = meta_path(root / "recordings", name)
        meta = read_meta(path)
        data = path.parent / meta.file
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
            clips, spectrum = _media(source)
            result = replace(result, clips=clips, spectrum=spectrum)
        stamp = database.stat()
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
                current=database.stat() == stamp and source == Archive.open(root, name, _step),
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
