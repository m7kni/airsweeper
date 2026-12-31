"""Read-only checks for operator-installed programs. Never run a file to inspect it."""

from __future__ import annotations

import os
import platform
import struct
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


def _libraries(file: BinaryIO, header: bytes, origin: Path, machine: str) -> bool:
    """Check direct dependencies on the two Linux image architectures, not ABI compatibility.

    Read only bounded ELF64 program headers and dynamic entries. The loader and ldd
    can run code. Never import libraries, follow a supplied interpreter or run either.
    """
    (table,) = struct.unpack_from("<Q", header, 32)
    stride, count = struct.unpack_from("<HH", header, 54)
    if stride != 56 or not 0 < count <= 256:
        raise ValueError("invalid program headers")
    loads = []
    entries = []
    executable = False
    for kind, flags, offset, address, _, size, _, _ in struct.iter_unpack(
        "<IIQQQQQQ", _read(file, table, count * stride)
    ):
        if kind == 1:  # PT_LOAD: virtual address to file offset
            loads.append((address, offset, size))
            executable |= bool(flags & 1)
        elif kind == 3:  # PT_INTERP
            if not 1 < size <= 256:
                return False
            interpreter = Path(os.fsdecode(_read(file, offset, size).removesuffix(b"\0")))
            if not interpreter.is_absolute() or not interpreter.is_file():
                return False
        elif kind == 2:  # PT_DYNAMIC
            if size > 16384 or entries:
                raise ValueError("invalid dynamic table")
            for tag, value in struct.iter_unpack("<QQ", _read(file, offset, size)):
                if tag == 0:
                    break
                entries.append((tag, value))
    if not executable or not int.from_bytes(header[24:32], "little"):
        raise ValueError("no executable entry point")
    tags = dict(entries)
    if 1 not in tags:  # DT_NEEDED
        return True
    strings = tags.get(5, -1)  # DT_STRTAB
    for address, offset, size in loads:
        if address <= strings < address + size:
            base = offset + strings - address
            break
    else:
        raise ValueError("no string table")

    def text(index: int) -> str:
        file.seek(base + index)
        token, end, _ = file.read(1024).partition(b"\0")
        if not end:
            raise ValueError("invalid library name")
        return os.fsdecode(token)

    paths = [Path("/lib"), Path("/usr/lib"), Path("/usr/local/lib")]
    paths.extend(root / f"{machine}-linux-gnu" for root in paths[:2])
    if (runpath := tags.get(29, tags.get(15))) is not None:  # DT_RUNPATH or DT_RPATH
        for part in text(runpath).split(":"):
            folder = Path(part.replace("${ORIGIN}", str(origin)).replace("$ORIGIN", str(origin)))
            if folder.is_absolute():
                paths.append(folder)
    needed = {text(value) for tag, value in entries if tag == 1}
    if len(paths) > 32 or len(needed) > 256:
        raise ValueError("too many library paths")
    return all(any((folder / name).is_file() for folder in paths) for name in needed)


def inspect(name: str, *, script: bool = False) -> tuple[Path | None, str]:
    """Accept one flat file or a distribution with bin/name and its own data and run path."""
    root = directory()
    if not root.is_absolute():
        return None, "not_executable"
    target = root / name
    try:
        if target.is_symlink():
            return None, "not_executable"
        if target.is_dir():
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
                if not _libraries(source, header, target.parent, machine):
                    return None, "missing_library"
            else:
                return None, "not_executable"
    except OSError, ValueError, OverflowError, IndexError, struct.error:
        return None, "not_executable"
    return target, "ready"
