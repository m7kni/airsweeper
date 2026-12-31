"""Ownership of interrupted dwells inside the locked continuous spool."""

import errno
import os
import re
import stat
import sys
from pathlib import Path

from airsweeper import sigmf

_ATTRIBUTE = "user.airsweeper.continuous-part-v1"


def _identity(part: Path, info: os.stat_result) -> bytes:
    # Size and ctime change with each write. An inode attribute disappears on
    # unlink, and binding it to the inode rejects copies preserving attributes.
    return f"{part.name}:{info.st_dev}:{info.st_ino}".encode("ascii")


def mark(part: Path, fd: int) -> bool:
    """Persist ownership before reading samples, where inode attributes exist."""
    if not hasattr(os, "setxattr"):
        return False
    try:
        os.setxattr(fd, _ATTRIBUTE, _identity(part, os.fstat(fd)), os.XATTR_CREATE)
    except OSError as error:
        if error.errno in (errno.ENOTSUP, errno.ENOSYS, errno.EPERM):
            return False
        raise
    os.fsync(fd)
    sigmf.sync_folder(part.parent)
    return True


def finish(part: Path, fd: int, marked: bool, *, interrupted: bool) -> None:
    """Check against the still-open writer before discarding or publishing."""
    info = part.lstat()
    if info.st_nlink != 1 or not os.path.samestat(info, os.fstat(fd)):
        raise ValueError("continuous recording part changed")
    if interrupted:
        part.unlink()
        sigmf.sync_folder(part.parent)
    elif marked:
        os.removexattr(fd, _ATTRIBUTE)


def _recover(part: Path) -> bool:
    if not hasattr(os, "getxattr") or not re.fullmatch(r"[0-9a-f]{32}\.part", part.name):
        return False
    try:
        info = part.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            return False
        marker = os.getxattr(part, _ATTRIBUTE, follow_symlinks=False)
        if marker != _identity(part, info) or part.lstat() != info:
            return False
        part.unlink()
    except OSError:
        return False
    return True


def recover(folder: Path) -> None:
    """Reclaim marked interruptions under the spool lock; report only counts."""
    kept = removed = 0
    for entry in folder.iterdir():
        if entry.name.endswith(".part"):
            if _recover(entry):
                removed += 1
            else:
                kept += 1
    if removed:
        sigmf.sync_folder(folder)
    if kept:
        print(f"unverified recording parts kept: {kept}", file=sys.stderr)
