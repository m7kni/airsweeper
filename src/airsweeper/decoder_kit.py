"""Inspect and copy an operator's unpacked SDRplay kit without loading vendor code."""

from __future__ import annotations

import os
import platform
import shutil
import struct
from pathlib import Path
from tempfile import TemporaryDirectory

SERVICE = Path("bin/sdrplay_apiService")
HEADER = Path("include/sdrplay_api.h")
LIBRARY = Path("lib/libsdrplay_api.so")
ACTIONS = {
    "missing": "Run airsweeper decoder-programs fetch sdrplay --kit /kit with a trusted unpacked kit.",
    "invalid": "Check kit files, links and permissions against the extra decoder guide.",
    "wrong_processor": "Supply the Linux service and libraries for the reported processor.",
    "installed": "Files only. API compatibility and devices not checked. Service startup separately requires AIRSWEEPER_SDRPLAY_ACCEPT_LICENSE=1.",
}


def _machine(path: Path, *, service: bool) -> int:
    # Both the shared object and a position-independent service can be ET_DYN.
    with path.open("rb") as stream:
        header = stream.read(64)
        kind, machine, version, entry, offset = struct.unpack_from("<HHIQQ", header, 16)
        stride, count = struct.unpack_from("<HH", header, 54)
        if (
            header[:7] != b"\x7fELF\x02\x01\x01"
            or version != 1
            or kind not in ((2, 3) if service else (3,))
            or (service and not entry)
            or stride != 56
            or not 0 < count <= 256
        ):
            raise ValueError("invalid ELF header")
        stream.seek(offset)
        table = stream.read(count * stride)
        if len(table) != count * stride or not any(
            tag == 1 and flags & 1 for tag, flags in struct.iter_unpack("<II48x", table)
        ):
            raise ValueError("no executable segment")
    return machine


def _files(kit: Path) -> dict[Path, Path]:
    # Copy the service, flat headers and API library family only. Follow library
    # aliases one basename at a time, never resolving a link outside lib.
    if kit.is_symlink() or any((kit / sub).is_symlink() for sub in ("bin", "include", "lib")):
        raise ValueError("linked folder")
    files = {SERVICE: kit / SERVICE}
    for path in (kit / "include").iterdir():
        if path.suffix == ".h":
            files[Path("include") / path.name] = path
    for path in (kit / "lib").iterdir():
        if path.name != LIBRARY.name and not path.name.startswith(LIBRARY.name + "."):
            continue
        target = path
        seen = set()
        while target.is_symlink():
            link = target.readlink()
            if link.parent != Path(".") or link.name in ("", "..") or target in seen:
                raise ValueError("invalid library link")
            seen.add(target)
            target = path.parent / link
        files[Path("lib") / path.name] = target
    if HEADER not in files or LIBRARY not in files:
        raise ValueError("incomplete kit")
    for path in files.values():
        if (
            path.is_symlink()
            or not path.is_file()
            or not path.stat().st_size
            or not os.access(path, os.R_OK)
        ):
            raise ValueError("unreadable file")
    return files


def inspect(kit: Path) -> str:
    """Report layout and CPU only. Never probe the API or start a service."""
    try:
        if not kit.is_absolute() or any(c in str(kit) for c in ",:") or kit.parent.is_symlink():
            return "invalid"
        if not kit.is_symlink() and not kit.exists():
            return "missing"
        files = _files(kit)
        if not os.access(files[SERVICE], os.X_OK):
            return "invalid"
        cpu = {"x86_64": 62, "aarch64": 183, "arm64": 183}.get(platform.machine())
        for name, path in files.items():
            if (name == SERVICE or name.parent == LIBRARY.parent) and _machine(
                path, service=name == SERVICE
            ) != cpu:
                return "wrong_processor"
    except OSError, ValueError, OverflowError, struct.error:
        return "invalid"
    return "installed"


def install(source: Path, destination: Path) -> None:
    """Stage regular copies, reserve an absent destination and publish the service last."""
    if (
        not destination.is_absolute()
        or destination.parent.is_symlink()
        or any(c in str(destination) for c in ",:")
    ):
        raise ValueError("unsupported destination")
    files = _files(source)
    destination.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=destination.parent) as temp:
        stage = Path(temp)
        for name, path in files.items():
            target = stage / name
            target.parent.mkdir(exist_ok=True)
            target.parent.chmod(0o755)
            shutil.copyfile(path, target, follow_symlinks=False)
            if target.is_symlink():
                raise ValueError("source changed")
            target.chmod(0o755 if name == SERVICE else 0o644)
        state = inspect(stage)
        if state != "installed":
            raise ValueError(state)
        published = []
        destination.mkdir()
        try:
            destination.chmod(0o755)
            for folder in ("include", "lib", "bin"):
                (stage / folder).rename(destination / folder)
                published.append(folder)
        except OSError:
            for folder in reversed(published):
                (destination / folder).rename(stage / folder)
            destination.rmdir()
            raise
