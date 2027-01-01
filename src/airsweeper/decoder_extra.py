"""Read-only checks for operator-installed programs. Never run a file to inspect it."""

from __future__ import annotations

import os
import platform
import stat
import struct
from collections import deque
from pathlib import Path
from typing import BinaryIO

DIRECTORY_VARIABLE = "AIRSWEEPER_DECODER_DIR"
ACTIONS = {
    "missing": "Copy a trusted program into the decoder folder.",
    "not_executable": "Check the file, its execute permission and the mount options.",
    "wrong_processor": "Use a Linux build for the reported processor.",
    "missing_library": "Supply the interpreter or libraries with the program using its own run path.",
    "wrong_version": "Check the build and replace its adjacent .version receipt.",
    "ready": "No action needed.",
}


def directory() -> Path:
    """The service mounts this folder read-only. An empty setting means the default."""
    return Path(os.getenv(DIRECTORY_VARIABLE) or "/decoders")


def _read(file: BinaryIO, offset: int, size: int) -> bytes:
    file.seek(offset)
    data = file.read(size)
    if len(data) != size:
        raise ValueError("short ELF field")
    return data


def _dynamic(file: BinaryIO, header: bytes, *, program: bool) -> tuple[list[str], str | None, str]:
    """Read bounded ELF64 tables only. Neither ldd nor the loader is safe for inspection."""
    (table,) = struct.unpack_from("<Q", header, 32)
    stride, count = struct.unpack_from("<HH", header, 54)
    if stride != 56 or not 0 < count <= 256:
        raise ValueError("invalid program headers")
    loads = []
    entries = []
    executable = dynamic = False
    for kind, flags, offset, address, _, size, _, _ in struct.iter_unpack(
        "<IIQQQQQQ", _read(file, table, count * stride)
    ):
        if kind == 1:  # PT_LOAD: virtual address to file offset
            loads.append((address, offset, size))
            executable |= bool(flags & 1)
        elif kind == 3:  # PT_INTERP
            if not program or not 1 < size <= 256:
                raise ValueError("invalid interpreter")
            interpreter = Path(os.fsdecode(_read(file, offset, size).removesuffix(b"\0")))
            if not interpreter.is_absolute() or not interpreter.is_file():
                raise FileNotFoundError("missing interpreter")
        elif kind == 2:  # PT_DYNAMIC
            if size > 16384 or dynamic:
                raise ValueError("invalid dynamic table")
            dynamic = True
            for tag, value in struct.iter_unpack("<QQ", _read(file, offset, size)):
                if tag == 0:
                    break
                entries.append((tag, value))
    if program and (not executable or not int.from_bytes(header[24:32], "little")):
        raise ValueError("no executable entry point")
    if not program and not (loads and dynamic):
        raise ValueError("invalid shared object")
    tags = dict(entries)
    if 1 not in tags:  # DT_NEEDED
        return [], None, ""
    strings = tags.get(5, -1)  # DT_STRTAB
    for address, offset, size in loads:
        if address <= strings < address + size:
            base = offset + strings - address
            break
    else:
        raise ValueError("no string table")

    def text(index: int) -> str:
        remaining = tags.get(10, 0) - index  # DT_STRSZ
        if remaining <= 0:
            raise ValueError("invalid string offset")
        file.seek(base + index)
        token, end, _ = file.read(min(1024, remaining)).partition(b"\0")
        if not end:
            raise ValueError("invalid library name")
        return os.fsdecode(token)

    needed = [text(value) for tag, value in entries if tag == 1]
    if len(needed) > 256 or any(not _basename(name) for name in needed):
        raise ValueError("invalid library list")
    return needed, text(tags[29]) if 29 in tags else None, text(tags[15]) if 15 in tags else ""


def _basename(name: str) -> bool:
    return name not in ("", ".", "..") and "/" not in name


def _folders(path: str, origin: Path, prefix: Path) -> tuple[Path, ...]:
    """Accept paths inside this distribution only. Never traverse a directory link."""
    folders = []
    parts = path.split(":")
    if len(parts) > 32:
        raise ValueError("too many library paths")
    for part in parts:
        folder = Path(part.replace("${ORIGIN}", str(origin)).replace("$ORIGIN", str(origin)))
        if not folder.is_relative_to(prefix):
            continue
        steps = folder.relative_to(prefix).parts
        if len(steps) > 16:
            raise ValueError("library path too deep")
        current = prefix
        for step in steps:
            if step == "..":
                if current == prefix:
                    raise ValueError("library path outside distribution")
                current = current.parent
            else:
                current /= step
                if current.is_symlink():
                    raise ValueError("linked library directory")
                if not current.is_dir():
                    break
        else:
            folders.append(current)
    return tuple(folders)


def _private(folder: Path, name: str) -> Path | None:
    # CMake installs local SONAME links. Allow only short chains in the same directory.
    path = folder / name
    for _ in range(8):
        try:
            mode = path.lstat().st_mode
        except FileNotFoundError:
            return None
        if stat.S_ISREG(mode):
            return path
        if not stat.S_ISLNK(mode) or not _basename(link := os.readlink(path)):
            raise ValueError("invalid private library")
        path = folder / link
    raise ValueError("too many library links")


def _shared(path: Path, header: bytes) -> tuple[list[str], str | None, str]:
    # Do not follow a replacement link or block on a pipe between lookup and open.
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as library:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("not a regular library file")
        elf = _read(library, 0, 64)
        if elf[:6] != header[:6] or elf[16:20] != b"\x03\x00" + header[18:20]:
            raise ValueError("incompatible shared object")
        return _dynamic(library, elf, program=False)


def _libraries(file: BinaryIO, header: bytes, target: Path, prefix: Path, machine: str) -> bool:
    """Walk private dependencies in load order. Trust the image's system packages as leaves."""
    system = [Path("/lib"), Path("/usr/lib"), Path("/usr/local/lib")]
    system.extend(root / f"{machine}-linux-gnu" for root in system[:2])
    try:
        initial = _dynamic(file, header, program=True)
    except FileNotFoundError:
        return False
    pending: deque[tuple[Path, tuple[Path, ...]]] = deque([(target, ())])
    loaded: set[str] = set()
    objects = edges = 0
    try:
        while pending:
            path, inherited = pending.popleft()
            objects += 1
            if objects > 64:
                return False
            needed, runpath, rpath = initial if objects == 1 else _shared(path, header)
            edges += len(needed)
            if edges > 512:
                return False
            # DT_RUNPATH suppresses ancestor searches for this lookup only. DT_RPATH
            # passes down the chain, expanded relative to the object declaring it.
            if runpath is None:
                inherited = _folders(rpath, path.parent, prefix) + inherited
                search = inherited
            else:
                search = _folders(runpath, path.parent, prefix)
            if len(search) > 32:
                return False
            for name in needed:
                if name in loaded:
                    continue
                loaded.add(name)
                for folder in search:
                    if local := _private(folder, name):
                        pending.append((local, inherited))
                        break
                else:
                    if not any((folder / name).is_file() for folder in system):
                        return False
    except OSError, ValueError, OverflowError, struct.error:
        return False
    return True


def inspect(name: str, *, script: bool = False) -> tuple[Path | None, str]:
    """Accept one flat file or a distribution with bin/name and its own data and run path."""
    root = directory()
    if not root.is_absolute():
        return None, "not_executable"
    target = root / name
    try:
        if target.is_symlink():
            return None, "not_executable"
        prefix = root
        if target.is_dir():
            prefix = target
            folder = target / "bin"
            target = folder / name
            if folder.is_symlink() or target.is_symlink():
                return None, "not_executable"
        elif not target.exists():
            return None, "missing"
        if not target.is_file() or not os.access(target, os.R_OK if script else os.R_OK | os.X_OK):
            return None, "not_executable"
        if script:
            return target, "ready"
        with target.open("rb") as source:
            header = source.read(256)
            if header.startswith(b"#!"):
                interpreter = Path(os.fsdecode(header[2:].split(b"\n", 1)[0].split()[0]))
                if (
                    not interpreter.is_absolute()
                    or not interpreter.is_file()
                    or not os.access(interpreter, os.X_OK)
                ):
                    return None, "missing_library"
            elif header.startswith(b"\x7fELF"):
                machine = platform.machine()
                expected = {"x86_64": 62, "aarch64": 183}.get(machine)
                if (
                    header[4:6] != b"\x02\x01"
                    or int.from_bytes(header[18:20], "little") != expected
                ):
                    return None, "wrong_processor"
                if not _libraries(source, header, target, prefix, machine):
                    return None, "missing_library"
            else:
                return None, "not_executable"
    except OSError, ValueError, OverflowError, IndexError, struct.error:
        return None, "not_executable"
    return target, "ready"
