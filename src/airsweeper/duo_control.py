"""Local RSPduo assignments. Share only a private directory, never radio settings."""

from __future__ import annotations

import errno
import fcntl
import os
import secrets
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TextIO

MODES = ("shared", "fixed", "first", "second")


@dataclass(frozen=True)
class Assignment:
    """A requested profile and the last visit the recorder started, not a tuning report."""

    revision: str
    requested: str
    started: str
    fixed: bool
    last: bool = False

    @classmethod
    def read(cls, file: TextIO) -> Assignment:
        revision, requested, started, fixed, last = file.read(128).split()
        if (
            len(revision) != 32
            or any(c not in "0123456789abcdef" for c in revision)
            or requested not in MODES
            or started not in MODES
            or fixed not in ("0", "1")
            or last not in ("0", "1")
        ):
            raise ValueError("invalid RSPduo assignment")
        return cls(revision, requested, started, fixed == "1", last == "1")

    def write(self, file: TextIO) -> None:
        file.seek(0)
        file.write(
            f"{self.revision} {self.requested} {self.started} {int(self.fixed)} {int(self.last)}\n"
        )
        file.truncate()
        file.flush()


@contextmanager
def _locked(folder: Path) -> Generator[TextIO]:
    with (folder / "assignment").open("r+", encoding="ascii") as file:
        fcntl.flock(file, fcntl.LOCK_EX)
        file.seek(0)
        yield file


@contextmanager
def session(folder: Path, *, fixed: bool, last: bool) -> Generator[str]:
    """Fence previous requests and release control even after a recorder crash."""
    details = folder.stat()
    if details.st_uid != os.geteuid() or details.st_mode & 0o077:
        raise PermissionError("use a private control directory owned by the recorder (chmod 700)")
    (folder / "assignment").touch(mode=0o600)
    with (folder / "recorder").open("a") as lease:
        with _locked(folder) as file:
            try:
                fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise OSError("RSPduo control directory already in use") from exc
            mode = "fixed" if fixed else "shared"
            Assignment(secrets.token_hex(16), mode, mode, fixed, last).write(file)
        try:
            yield mode
        finally:
            with _locked(folder):
                fcntl.flock(lease, fcntl.LOCK_UN)


def start_visit(folder: Path, *, last: bool) -> str:
    """Sample the request between visits. Close assignments before the final visit."""
    with _locked(folder) as file:
        try:
            state = Assignment.read(file)
        except ValueError as exc:
            raise OSError(errno.EINVAL, "invalid RSPduo assignment") from exc
        replace(state, started=state.requested, last=last).write(file)
        return state.requested


def control(folder: Path, revision: str = "", mode: str = "") -> Assignment | None:
    """Read a live assignment, or replace it if it still matches the viewer."""
    with _locked(folder) as file, (folder / "recorder").open("r+") as lease:
        try:
            fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            pass  # The recorder owns the lease.
        else:
            return None
        state = Assignment.read(file)
        if mode:
            if (
                state.last
                or revision != state.revision
                or mode not in MODES
                or (mode == "fixed" and not state.fixed)
            ):
                raise ValueError("unavailable assignment")
            state = replace(state, revision=secrets.token_hex(16), requested=mode)
            state.write(file)
        return state
