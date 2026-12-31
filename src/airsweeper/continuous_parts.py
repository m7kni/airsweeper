"""Ownership of interrupted dwells inside the locked continuous spool."""

import errno
import os
import re
import stat
import sys
from pathlib import Path
from tempfile import mkdtemp

from airsweeper import sigmf

_ATTRIBUTE = "user.airsweeper.continuous-part-v1"
_RETIRING = "retiring-part-"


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


def _retire(part: Path, fd: int, *, marked: bool) -> bool:
    # The spool lock excludes other recorders, not replacements by name.
    # Pin the inode and move into a fresh private directory. Never unlink the
    # public name or automatically remove an uncertain retirement directory.
    before = os.fstat(fd)
    retired = Path(mkdtemp(dir=part.parent, prefix=_RETIRING))
    directory = os.open(retired, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.rename(part, part.name, dst_dir_fd=directory)
        os.fsync(directory)
        sigmf.sync_folder(part.parent)
        moved = os.stat(part.name, dir_fd=directory, follow_symlinks=False)
        if (
            not os.path.samestat(before, moved)
            or moved.st_nlink != 1
            or moved.st_size != before.st_size
            or moved.st_mtime_ns != before.st_mtime_ns
            or (marked and os.getxattr(fd, _ATTRIBUTE) != _identity(part, before))
        ):
            return False
        os.unlink(part.name, dir_fd=directory)
    finally:
        os.close(directory)
    retired.rmdir()
    sigmf.sync_folder(part.parent)
    return True


def finish(part: Path, fd: int, marked: bool, *, interrupted: bool) -> None:
    """Check against the still-open writer before discarding or publishing."""
    try:
        info = part.lstat()
    except OSError:
        raise ValueError("cannot verify continuous recording part") from None
    if info.st_nlink != 1 or not os.path.samestat(info, os.fstat(fd)):
        raise ValueError("continuous recording part changed")
    if not interrupted:
        # Keep the mark through flush, sync and rename. It binds the original
        # .part name, so it is inert on the renamed raw file and disappears with
        # that inode when the verified compressed copy replaces it.
        return
    try:
        if _retire(part, fd, marked=marked):
            return
    except OSError:
        raise ValueError("could not retire interrupted recording part") from None
    raise ValueError("changed recording part preserved in retirement folder")


def _recover(part: Path) -> bool:
    if not hasattr(os, "getxattr") or not re.fullmatch(r"[0-9a-f]{32}\.part", part.name):
        return False
    try:
        info = part.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            return False
        if os.getxattr(part, _ATTRIBUTE, follow_symlinks=False) != _identity(part, info):
            return False
        fd = os.open(part, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            if os.fstat(fd) != info or os.getxattr(fd, _ATTRIBUTE) != _identity(part, info):
                return False
            return _retire(part, fd, marked=True)
        finally:
            os.close(fd)
    except OSError:
        return False


def recover(folder: Path) -> None:
    """Reclaim marked interruptions under the spool lock; report only counts."""
    kept = 0
    for entry in tuple(folder.iterdir()):
        if entry.name.endswith(".part"):
            if not _recover(entry):
                kept += 1
        elif entry.name.startswith(_RETIRING):
            # A mismatch or an interrupted retirement needs manual inspection.
            kept += 1
    if kept:
        print(f"unverified recording parts kept: {kept}", file=sys.stderr)
