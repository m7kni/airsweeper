"""Write and retain full PostgreSQL custom archives without serving the viewer."""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import signal
import stat
import subprocess
import sys
import time
from collections.abc import Sequence
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from tempfile import NamedTemporaryFile

from airsweeper import diagnostics, telemetry

_ARCHIVE = re.compile(r"airsweeper-db-([0-9]{8}T[0-9]{12}Z)\.dump")
_STAMP = "%Y%m%dT%H%M%S%fZ"
_STATE = ".airsweeper-db-backup.json"


class _BackupError(Exception):
    """A fixed, operator-safe failure message."""


@dataclass
class _Result:
    last: tuple[float, int] | None = None

    def success(self, name: str, size: int) -> None:
        stamp = name.removeprefix("airsweeper-db-").removesuffix(".dump")
        self.last = datetime.strptime(stamp, _STAMP).replace(tzinfo=UTC).timestamp(), size


def _owned(info: os.stat_result) -> bool:
    return info.st_uid == os.getuid() and not info.st_mode & 0o077


def _identity(info: os.stat_result) -> list[int]:
    return [info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size]


def _matches(path: Path, record: object) -> bool:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    return stat.S_ISREG(info.st_mode) and _owned(info) and _identity(info) == record


def _tracked(folder: Path) -> dict[str, list[int]]:
    state = folder / _STATE
    try:
        info = state.lstat()
    except FileNotFoundError:
        return {}
    if not stat.S_ISREG(info.st_mode) or not _owned(info):
        raise _BackupError("backup state must be a private regular file")
    try:
        records = json.loads(state.read_text())
        if not isinstance(records, dict) or any(not _ARCHIVE.fullmatch(n) for n in records):
            raise ValueError
        return {name: record for name, record in records.items() if _matches(folder / name, record)}
    except ValueError:
        raise _BackupError("backup state is unreadable; no archives were removed") from None


def _save(folder: Path, records: dict[str, list[int]]) -> None:
    with NamedTemporaryFile(mode="w", dir=folder, prefix=".state-", delete=False) as staged:
        staging = Path(staged.name)
        try:
            json.dump(records, staged)
            staged.flush()
            os.fsync(staged.fileno())
            staging.replace(folder / _STATE)
        finally:
            staging.unlink(missing_ok=True)


def _backup(folder: Path, service_file: Path, keep: int, result: _Result) -> Path:
    folder.mkdir(mode=0o700, exist_ok=True)
    fd = os.open(folder, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        if not _owned(os.fstat(fd)):
            raise _BackupError("backup directory must be private and owned by the backup user")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise _BackupError("another backup is running in this directory") from None
        records = _tracked(folder)
        if records:
            last = next(reversed(records))
            result.success(last, records[last][-1])
        service_file = service_file.absolute()
        info = service_file.lstat()
        if not stat.S_ISREG(info.st_mode) or not _owned(info):
            raise _BackupError(
                "PostgreSQL service file must be private and owned by the backup user"
            )
        # Only libpq reads the connection fields. Ignore ambient PG defaults and
        # never forward exporter settings, stderr or connection details.
        env = {"PATH": os.environ.get("PATH", os.defpath)}
        connect = {
            **env,
            "PGSERVICEFILE": str(service_file),
            "PGSERVICE": "airsweeper-backup",
            "PGCONNECT_TIMEOUT": "10",
            "PGPASSFILE": os.devnull,
        }
        with NamedTemporaryFile(dir=folder, prefix=".dump-", suffix=".partial") as staged:
            dump = subprocess.run(
                ["pg_dump", "--format=custom", "--no-password"],
                stdin=subprocess.DEVNULL,
                stdout=staged,
                stderr=subprocess.DEVNULL,
                env=connect,
                check=False,
            )
            if dump.returncode:
                raise _BackupError("pg_dump failed; check the connection, client, grants and space")
            os.fsync(staged.fileno())
            staged.seek(0)
            listing = subprocess.run(
                ["pg_restore", "--list"],
                stdin=staged,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                env=env,
                check=False,
            )
            if listing.returncode:
                raise _BackupError("pg_restore could not list the new archive")
            path = folder / f"airsweeper-db-{datetime.now(UTC).strftime(_STAMP)}.dump"
            if path.name in records:
                raise _BackupError("archive name already exists")
            identity = _identity(os.fstat(staged.fileno()))
            records[path.name] = identity
            # Record which file belongs to this job before publishing. If the
            # process stops between these steps, the missing entry is ignored.
            _save(folder, records)
            os.link(staged.name, path)  # Atomic, and never overwrites an existing archive.
            os.fsync(fd)
            result.success(path.name, identity[-1])
        for name in list(records)[:-keep]:
            old = folder / name
            if _matches(old, records[name]):
                old.unlink()
        return path
    finally:
        os.close(fd)


def _report(result: _Result, elapsed: float, failed: bool) -> None:
    with suppress(AttributeError, OSError, RuntimeError, TypeError, ValueError):
        if signals := telemetry.request_signals("airsweeper.viewer.backup"):
            _, meter, _ = signals
            meter.create_gauge("radio.backup.duration", unit="s").set(elapsed)
            meter.create_gauge("radio.backup.failures", unit="{failure}").set(int(failed))
            if result.last is not None:
                stamp, size = result.last
                meter.create_gauge("radio.backup.last_success", unit="s").set(stamp)
                meter.create_gauge("radio.backup.size", unit="By").set(size)


def main(argv: Sequence[str] | None = None, *, prog: str | None = None) -> int:
    """Dump and check an archive, then apply retention. Exit nonzero on failure."""
    parser = argparse.ArgumentParser(prog=prog, description=__doc__)
    parser.add_argument("directory", type=Path, help="private backup directory")
    parser.add_argument(
        "--service-file", type=Path, required=True, help="private libpq service file"
    )
    parser.add_argument("--keep", type=int, default=7, help="number of successful archives to keep")
    args = parser.parse_args(argv)
    if args.keep < 1:
        parser.error("--keep must be at least 1")
    result = _Result()
    started = time.monotonic()
    previous = signal.signal(signal.SIGTERM, signal.default_int_handler)
    try:
        with diagnostics.command("viewer-backup-db") as run:
            failed = True
            try:
                path = _backup(args.directory, args.service_file, args.keep, result)
            except _BackupError as error:
                message = str(error)
            except FileNotFoundError:
                message = "a PostgreSQL client, service file or backup path is missing"
            except OSError:
                message = "could not save or retain archives; check permissions and free space"
            except KeyboardInterrupt:
                message = "database backup interrupted"
            else:
                assert result.last is not None
                print(f"saved {path.name} ({result.last[1]} bytes)")
                failed = False
                return 0
            finally:
                _report(result, time.monotonic() - started, failed)
            if run:
                run.error = "BackupFailed"
            print(f"database backup: {message}", file=sys.stderr)
            return 1
    finally:
        signal.signal(signal.SIGTERM, previous)


if __name__ == "__main__":
    sys.exit(main())
