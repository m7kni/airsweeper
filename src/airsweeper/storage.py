"""The data folder: where things are, how full it is, and how recordings are removed or adopted."""

from __future__ import annotations

import shutil
from dataclasses import dataclass
from pathlib import Path

from airsweeper.catalogue import Catalogue, start_utc
from airsweeper.config import Config
from airsweeper.sigmf import (
    Meta,
    RecordingError,
    finish_staging,
    mark_removed,
    meta_path,
    read_meta,
)

GB = 1_000_000_000


@dataclass(frozen=True, slots=True)
class Folder:
    root: Path

    @property
    def recordings(self) -> Path:
        return self.root / "recordings"

    @property
    def catalogue(self) -> Path:
        return self.root / "catalogue.db"

    @property
    def config(self) -> Path:
        return self.root / "config.toml"

    @property
    def working(self) -> Path:
        return self.root / "working"

    def make(self) -> None:
        for folder in (self.root, self.recordings, self.root / "spectra", self.working):
            folder.mkdir(mode=0o700, parents=True, exist_ok=True)

    def free(self) -> int:
        return shutil.disk_usage(self.root).free

    def used(self) -> int:
        return sum(entry.stat().st_size for entry in self.recordings.iterdir() if entry.is_file())


def survey_path(root: Path, name: str) -> Path:
    return root / "spectra" / f"{name}.npz"


def is_prepared(folder: Folder, name: str) -> bool:
    """Whether a recording is archived and has a survey, so that only the examination is left."""
    try:
        meta = read_meta(meta_path(folder.recordings, name))
    except RecordingError:
        return False
    return bool(meta.frames) and survey_path(folder.root, name).exists()


def lacks_room(
    folder: Folder, config: Config, wanted: float = 0, paused: bool = False
) -> str | None:
    """Why there is no room for wanted more bytes, or None. Once paused, 5% more room is needed to go on."""
    margin = 1.05 if paused else 1.0
    reserve = config.storage.reserve_gb * GB
    if folder.free() - wanted < reserve * margin:
        return f"less than {config.storage.reserve_gb:g} GB would be left free on the disk"
    limit = config.storage.limit_gb * GB
    if limit and folder.used() + wanted > limit / margin:
        return f"recordings have reached the limit of {config.storage.limit_gb:g} GB"
    return None


def remove(folder: Folder, catalogue: Catalogue, recording: int) -> int:
    """Delete the samples of a recording and keep its results. Returns the bytes freed."""
    with catalogue.transaction():
        return _remove(folder, catalogue, recording)


def _remove(folder: Folder, catalogue: Catalogue, recording: int) -> int:
    """Remove under the caller's write transaction, which stays open through unlink."""
    row = catalogue.rows("SELECT name, state, bytes FROM recording WHERE id = ?", (recording,))[0]
    if row["state"] == "removed" and not row["bytes"]:
        return 0
    path = meta_path(folder.recordings, row["name"])
    meta = read_meta(path) if path.exists() else None
    if meta and not meta.removed:
        # The sidecar is the recovery record if the unlink or database commit fails.
        mark_removed(folder.recordings, meta)
    catalogue.db.execute(
        "UPDATE recording SET state = 'removed', bytes = 0, attempts = 0, error = NULL WHERE id = ?",
        (recording,),
    )
    if meta:
        (folder.recordings / meta.file).unlink(missing_ok=True)
    return row["bytes"]


def remove_oldest(folder: Folder, config: Config, catalogue: Catalogue, wanted: float = 0) -> int:
    """Only when the user asked for it: make room for wanted bytes by deleting the oldest analysed samples."""
    count = 0
    while config.storage.delete_oldest and lacks_room(folder, config, wanted, paused=True):
        with catalogue.transaction():
            # Another recorder may already have made room while we waited for the write lock.
            if not lacks_room(folder, config, wanted, paused=True):
                break
            rows = catalogue.rows(
                "SELECT id, start_utc(start) AS at FROM recording WHERE state = 'done'"
                " ORDER BY at NULLS LAST, id LIMIT 1"
            )
            if not rows or rows[0]["at"] is None:
                break
            if config.storage.require_loss_report:
                from airsweeper.loss import report

                # Never reuse a preview or skip a blocked recording to delete a newer one.
                if not report(folder, catalogue.db, rows[0]["id"]).passed:
                    break
            _remove(folder, catalogue, rows[0]["id"])
        count += 1
    return count


def finish_archive(folder: Folder, meta: Meta, keep_raw: bool) -> str | None:
    """Report recovery failures with both paths, never choose a winner by name alone."""
    raw = folder.recordings / f"{meta.name}.sigmf-data"
    data = folder.recordings / meta.file
    try:
        if meta.frames:
            finish_staging(folder.recordings, meta, keep_raw=keep_raw)
        elif meta.file.endswith(".zst"):
            raise RecordingError("missing frame index")
        elif (other := raw.with_name(raw.name + ".zst")).exists():
            return f"unexpected {other.name}; kept original {data.name}"
    except (RecordingError, OSError, ValueError, TypeError, KeyError, OverflowError) as error:
        return f"{data.name}: {error}; kept original {raw.name}"
    return None


def adopt(folder: Folder, catalogue: Catalogue, *, keep_raw: bool = False) -> list[str]:
    """Make the catalogue match the metadata files, which are the truth. Returns the names of damaged ones."""
    damaged = []
    for path in sorted(folder.recordings.glob("*.sigmf-meta")):
        try:
            meta = read_meta(path)
        except RecordingError, ValueError, TypeError, OverflowError:
            original = path.with_suffix(".sigmf-data")
            damaged.append(
                path.name + (f"; kept original {original.name}" if original.exists() else "")
            )
            continue
        if start_utc(meta.start) is None:
            damaged.append(path.name)
            continue
        data = folder.recordings / meta.file
        raw = folder.recordings / f"{meta.name}.sigmf-data"
        if meta.removed:
            for restored in {data, raw, raw.with_name(raw.name + ".zst")}:
                if restored.exists():
                    damaged.append(f"{path.name} marks removal; kept {restored.name}")
            catalogue.add_recording(meta, 0)
            continue
        if not data.exists() or not data.stat().st_size:
            damaged.append(
                f"{path.name}: missing or empty {data.name}"
                + (f"; kept original {raw.name}" if raw != data and raw.exists() else "")
            )
            continue
        if problem := finish_archive(folder, meta, keep_raw):
            damaged.append(problem)
            continue
        surveyed = survey_path(folder.root, meta.name).exists()
        catalogue.add_recording(meta, data.stat().st_size, surveyed=surveyed)
    return damaged
