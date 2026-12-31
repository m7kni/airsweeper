"""Keep the plaintext snapshot and retention records beside the collection, not the backup."""

from __future__ import annotations

import fcntl
import json
import os
import re
import sqlite3
import subprocess
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from airsweeper.web.collection import DB, checksum, identifier, transfer


def _age(source: Path, output: Path, identity: Path, *, decrypt: bool) -> None:
    if not identity.is_file():
        raise ValueError("Missing age identity file. Supply the recovery key with --identity")
    action = "--decrypt" if decrypt else "--encrypt"
    with source.open("rb") as data, output.open("xb") as result:
        try:
            subprocess.run(
                ["age", action, "-i", str(identity.resolve())],
                stdin=data,
                stdout=result,
                stderr=subprocess.DEVNULL,
                check=True,
                timeout=1800,
            )
        except FileNotFoundError as error:
            raise ValueError("Install age to back up or recover a collection") from error
        except subprocess.SubprocessError as error:
            operation = "decrypt" if decrypt else "encrypt"
            raise ValueError(
                f"Could not {operation} collection. Check the age identity and file"
            ) from error
        os.fsync(result.fileno())


def _check(snapshot: Path) -> None:
    with closing(sqlite3.connect(snapshot.as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("SELECT slug FROM entries LIMIT 1")
        db.execute("SELECT id FROM sightings LIMIT 1")
        if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            raise ValueError("Collection failed SQLite integrity check")


def save(folder: Path, directory: Path, identity: Path, keep: int) -> Path:
    """Publish a new, verified file before pruning this collection's previous exports."""
    if keep < 1:
        raise ValueError("Keep at least one backup")
    directory = directory.resolve()
    if identity.resolve().is_relative_to(directory):
        raise ValueError("Keep the age identity outside the backup directory")
    if folder.resolve().is_relative_to(directory) or directory.is_relative_to(folder.resolve()):
        raise ValueError("Keep the backup directory separate from the collection")
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    history = folder / ("backups-" + identifier(str(directory)) + ".json")
    with (folder / "backup.lock").open("a") as lock, TemporaryDirectory(dir=folder) as work:
        fcntl.flock(lock, fcntl.LOCK_EX)
        previous = json.loads(history.read_text()) if history.exists() else []
        export = Path(work) / "export"
        transfer(folder, export, restore=False)
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
        archive = directory / f"collection-{stamp}-{uuid4().hex}.age"
        with TemporaryDirectory(dir=directory) as stage:
            partial = Path(stage) / "partial"
            check = Path(work) / DB
            _age(export / DB, partial, identity, decrypt=False)
            _age(partial, check, identity, decrypt=True)
            if checksum(check) != (export / "SHA256").read_text().strip():
                raise ValueError("Backup read-back does not match the collection")
            _check(check)
            digest = checksum(partial)
            os.link(partial, archive)
        fd = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
        previous.append([archive.name, digest])
        for name, expected in previous[:-keep]:
            if not re.fullmatch(r"collection-[0-9]{8}T[0-9]{6}Z-[a-f0-9]{32}\.age", name):
                continue
            old = directory / name
            if not old.is_symlink() and old.is_file() and checksum(old) == expected:
                old.unlink()
        records = Path(work) / "history"
        records.write_text(json.dumps(previous[-keep:]))
        records.replace(history)
        return archive


def recover(archive: Path, folder: Path, identity: Path) -> None:
    """Authenticate and check an encrypted SQLite snapshot before creating a collection."""
    folder.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with TemporaryDirectory(dir=folder.parent) as work:
        snapshot = Path(work) / DB
        _age(archive, snapshot, identity, decrypt=True)
        _check(snapshot)
        (Path(work) / "SHA256").write_text(checksum(snapshot))
        transfer(Path(work), folder, restore=True)
