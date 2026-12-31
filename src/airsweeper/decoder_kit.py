"""Read selected files from the verified SDRplay release. Never execute the installer."""

from __future__ import annotations

import hashlib
import io
import os
import platform
import struct
import tarfile
import zlib
from pathlib import Path
from tempfile import TemporaryDirectory

SIZE = 511429
_OFFSET = 12758  # First gzip byte after the Makeself header in the pinned 3.15.2 file.
_ARCH = {"x86_64": "amd64", "aarch64": "arm64", "arm64": "arm64"}
# Standard sha256sum inventory for the installer and selected archive members.
SHA256SUMS = """\
3a97ca764263bbe76fb0f2220e6408942357e8864c19e1408a6d6987af382fe3  SDRplay_RSP_API-Linux-3.15.2.run
532fd2400db3ef22c88e32c1ad9e8538b00406d9455932464f76307d2e61bd1a  amd64/sdrplay_apiService
f77317e56b0b068672d888cc547dff019b9bd3bcca5fb328ebf5da60def056fd  amd64/libsdrplay_api.so.3.15
6f66cea632d90bb3e39dbe8d042ed986ff9931bff7c36d4546c6806edaa46107  arm64/sdrplay_apiService
0ed3a5b3965d5c6fdfe49dbf6a05096b1bc6f188b3da073c2ca33a5dcd96bf5c  arm64/libsdrplay_api.so.3.15
b4a4036041f51682cc75a7f7219afdb26af8596c277e1876b3b4010b20663d67  inc/sdrplay_api.h
7dcf421ca60a2fce63064eece569a15b128c1dd538d12daa8fcf5e8abea8312c  sdrplay_license.txt
"""
SHA256: dict[str, str] = {
    name: digest for digest, name in (line.split("  ") for line in SHA256SUMS.splitlines())
}
SERVICE = Path("bin/sdrplay_apiService")
HEADER = Path("include/sdrplay_api.h")
LIBRARY = Path("lib/libsdrplay_api.so")
ACTIONS = {
    "missing": "Use fetch sdrplay on Linux. For offline installation add --input /vendor.run.",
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


_VERSIONED = Path("lib/libsdrplay_api.so.3.15")
_MAJOR = Path("lib/libsdrplay_api.so.3")
_LICENCE = Path("sdrplay_license.txt")


def _required() -> dict[str, Path]:
    arch = _ARCH.get(platform.machine())
    if not arch:
        raise ValueError("wrong_processor")
    return {
        f"{arch}/{SERVICE.name}": SERVICE,
        f"{arch}/{_VERSIONED.name}": _VERSIONED,
        "inc/sdrplay_api.h": HEADER,
        _LICENCE.name: _LICENCE,
    }


def _members(data: bytes) -> dict[Path, bytes]:
    required = _required()
    files = {}
    with tarfile.open(fileobj=io.BytesIO(data[_OFFSET:]), mode="r:gz") as archive:
        for member in archive:
            name = member.name.removeprefix("./")
            target = required.get(name)
            if target is None:
                if not name.startswith("inc/") or not name.endswith(".h") or name.count("/") != 1:
                    continue
                target = Path("include") / name[4:]
            if not member.isreg() or target in files or not 0 < member.size <= 8 * 1024 * 1024:
                raise ValueError("invalid member")
            stream = archive.extractfile(member)
            if stream is None:
                raise ValueError("missing member")
            with stream:
                files[target] = stream.read()
    if not set(required.values()) <= files.keys() or len(files) != 13:
        raise ValueError("incomplete archive")
    return files


def _files(kit: Path) -> dict[Path, Path]:
    # Follow library aliases one basename at a time, never outside lib.
    if kit.is_symlink() or any((kit / sub).is_symlink() for sub in ("bin", "include", "lib")):
        raise ValueError("linked folder")
    files = {SERVICE: kit / SERVICE, _LICENCE: kit / _LICENCE}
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
    if (
        not {HEADER, LIBRARY, _MAJOR, _VERSIONED} <= files.keys()
        or sum(p.parent == HEADER.parent for p in files) != 10
    ):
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
        for name, target in _required().items():
            with files[target].open("rb") as stream:
                if hashlib.file_digest(stream, "sha256").hexdigest() != SHA256[name]:
                    return "invalid"
        if any(files[alias] != kit / _VERSIONED for alias in (LIBRARY, _MAJOR)):
            return "invalid"
    except OSError, ValueError, OverflowError, struct.error:
        return "invalid"
    return "installed"


def install(data: bytes, destination: Path) -> None:
    """Stage an already hash-verified archive and publish the service last."""
    if (
        not destination.is_absolute()
        or destination.parent.is_symlink()
        or any(c in str(destination) for c in ",:")
    ):
        raise ValueError("unsupported destination")
    try:
        files = _members(data)
    except tarfile.TarError, EOFError, zlib.error:
        raise ValueError("invalid archive") from None
    destination.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=destination.parent) as temp:
        stage = Path(temp)
        for name, content in files.items():
            target = stage / name
            if target.parent != stage:
                target.parent.mkdir(exist_ok=True)
                target.parent.chmod(0o755)
            target.write_bytes(content)
            target.chmod(0o755 if name == SERVICE else 0o644)
        (stage / _MAJOR).symlink_to(_VERSIONED.name)
        (stage / LIBRARY).symlink_to(_MAJOR.name)
        state = inspect(stage)
        if state != "installed":
            raise ValueError(state)
        published = []
        destination.mkdir()
        try:
            destination.chmod(0o755)
            for folder in ("include", "lib", _LICENCE.name, "bin"):
                (stage / folder).rename(destination / folder)
                published.append(folder)
        except OSError:
            for folder in reversed(published):
                (destination / folder).rename(stage / folder)
            destination.rmdir()
            raise
