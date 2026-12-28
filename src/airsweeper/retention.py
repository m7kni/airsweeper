"""Offline retention of derived IQZ copies only. Originals never enter the deletion set."""

from __future__ import annotations

import fcntl
import json
import os
from contextlib import ExitStack, closing
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory

from airsweeper.catalogue import Catalogue
from airsweeper.config import Retention
from airsweeper.model import Certainty
from airsweeper.sigmf import RecordingError, file_sha512, meta_path, read_meta, sync_folder
from airsweeper.sigmf_bundle import export, inputs
from airsweeper.storage import Folder


@dataclass(frozen=True)
class Copy:
    name: str
    directory: Path
    start: datetime
    pass_name: str
    size: int
    pin: str

    @property
    def cache(self) -> Path:
        return self.directory / "wide.iqz"


def _regular(path: Path) -> None:
    if path.is_symlink() or not path.is_file() or path.stat().st_nlink != 1:
        raise RecordingError("expected an independent regular file")


def _receipt(folder: Folder, name: str, cache: Path) -> dict:
    """Bind the exact generated copy to the current parent, including its sidecar."""
    sidecar = meta_path(folder.recordings, name)
    meta = read_meta(sidecar)
    data = folder.recordings / meta.file
    if meta.removed or data.is_symlink() or sidecar.is_symlink() or folder.recordings.is_symlink():
        raise RecordingError("need an intact local original")
    _regular(cache)
    original = file_sha512(data)
    if json.loads(sidecar.read_text("utf-8"))["global"].get("core:sha512", original) != original:
        raise RecordingError("original dataset hash mismatch")
    return {
        "name": name,
        "metadata": file_sha512(sidecar),
        "original": original,
        "copy": file_sha512(cache),
    }


def _pin(catalogue: Catalogue, ident: int, name: str, policy: Retention) -> str:
    if name in policy.pin:
        return "manual"
    rows = catalogue.rows(
        "SELECT o.certainty, s.visits FROM observation o LEFT JOIN signal s ON s.id=o.signal"
        " WHERE o.recording=?",
        (ident,),
    )
    if not rows:
        return "no observations"
    for row in rows:
        if "unknown" in policy.auto_pin and row["certainty"] == Certainty.UNKNOWN:
            return "unknown"
        if "decoded" in policy.auto_pin and row["certainty"] == Certainty.DECODED:
            return "decoded"
        if "rare" in policy.auto_pin and (row["visits"] or 0) <= 1:
            return "rare"
    return ""


def _add(folder: Folder, catalogue: Catalogue, item: Copy) -> None:
    directory = item.directory
    directory.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=directory.parent) as tmp:
        stage = Path(tmp) / "cache"
        cache = stage / item.cache.name
        export(folder, catalogue, [item.name], cache)
        receipt = _receipt(folder, item.name, cache)
        (stage / "receipt.json").write_text(json.dumps(receipt), encoding="utf-8")
        stage.rename(directory)


def _carve(folder: Folder, catalogue: Catalogue, item: Copy, *, apply: bool) -> None:
    directory = item.directory
    receipt = directory / "receipt.json"
    _regular(receipt)
    expected = json.loads(receipt.read_text("utf-8"))
    if expected != _receipt(folder, item.name, item.cache):
        raise RecordingError("copy or original has changed")
    destination = directory / "clips"
    if destination.exists() or destination.is_symlink():
        raise RecordingError("clips already exist; keeping the wide copy")
    if not apply:
        return
    with TemporaryDirectory(dir=directory) as tmp:
        stage = Path(tmp) / "clips"
        manifest = stage / "signals.sigmf-collection"
        export(folder, catalogue, [item.name], manifest, clips=True)
        # Reopen from the manifest, not the writer's list. Check both levels of hashes.
        with inputs(manifest, move=False) as pairs:
            for pair in pairs:
                digest = json.loads(pair.read_text("utf-8"))["global"]["core:sha512"]
                if digest != file_sha512(pair.with_suffix(".sigmf-data")):
                    raise RecordingError("clip did not read back")
        for path in stage.iterdir():
            with path.open("rb") as handle:
                os.fsync(handle.fileno())
        sync_folder(stage)
        stage.rename(destination)
        sync_folder(directory)
    if directory.resolve() != directory or expected != _receipt(folder, item.name, item.cache):
        raise RecordingError("copy or original changed during carving")
    item.cache.unlink()
    sync_folder(directory)


def run(folder: Folder, policy: Retention, *, apply: bool, cache: str | None) -> None:
    """Plan in capture order. A TTL applies first, then a budget on remaining wide copies."""
    if apply and not policy.enabled:
        raise RecordingError("set retention.enabled = true to manage derived copies")
    if not cache and not (policy.budget_mb or policy.ttl_hours or policy.pass_hours):
        raise RecordingError("set a derived copy budget or lifetime first")
    root = folder.root / "derived-iq"
    now = datetime.now(UTC)
    with ExitStack() as stack:
        catalogue = stack.enter_context(closing(Catalogue(folder.catalogue, readonly=True)))
        if apply:
            lock = stack.enter_context((folder.root / "analyse.lock").open("a"))
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        copies: list[Copy] = []
        rows = catalogue.rows(
            "SELECT id, name, start_utc(start) AS at FROM recording WHERE state='done'"
            " AND (? IS NULL OR name=?) ORDER BY at, id",
            (cache, cache),
        )
        for row in rows:
            name = row["name"]
            if not row["at"] or Path(name).name != name or name.startswith("."):
                raise RecordingError("invalid recording name or time")
            at = datetime.fromisoformat(row["at"])
            directory = root / at.date().isoformat() / str(row["id"])
            if directory.resolve() != directory:
                raise RecordingError("linked derived directory")
            if cache is None and not directory.exists():
                continue
            path = directory / "wide.iqz"
            if cache is None and not path.exists() and not path.is_symlink():
                continue
            if cache is not None and directory.exists():
                raise RecordingError("copy already managed")
            if cache is None:
                _regular(path)
            meta = read_meta(meta_path(folder.recordings, name))
            if meta.format != "ci16_le" or meta.removed:
                raise RecordingError("need a kept ci16_le recording")
            item = Copy(
                name,
                directory,
                at,
                meta.pass_name,
                path.stat().st_size if cache is None else 0,
                _pin(catalogue, row["id"], name, policy),
            )
            if cache is not None:
                if apply:
                    _add(folder, catalogue, item)
                print(f"{'cached' if apply else 'would cache'} {name}")
                return
            copies.append(item)
        if cache is not None:
            raise RecordingError("need a finished recording to cache")
        hours = dict(policy.pass_hours)
        remaining = sum(item.size for item in copies)
        due = set()
        for item in copies:
            ttl = hours.get(item.pass_name, policy.ttl_hours)
            if not item.pin and ttl and (now - item.start).total_seconds() >= ttl * 3600:
                due.add(item)
                remaining -= item.size
        for item in copies:
            if item.pin:
                print(f"keep {item.name}: {item.pin}")
                continue
            if item not in due:
                if not policy.budget_mb or remaining <= policy.budget_mb * 1_000_000:
                    continue
                remaining -= item.size
            _carve(folder, catalogue, item, apply=apply)
            print(
                f"{'replaced' if apply else 'would replace'} derived copy of {item.name} with clips"
            )
        if policy.budget_mb and remaining > policy.budget_mb * 1_000_000:
            print("pinned copies exceed the budget")
