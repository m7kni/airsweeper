"""Stage runtime package notices from the offline 20261231-6 text export."""

import argparse
import hashlib
import json
import os
import re
import stat
from pathlib import Path

INDEXES = {
    "amd64": "baccde3a9616b09d343036cf391b13e61a85ed23c7218d8c4e24e9ca2bae4a33",
    "arm64": "f42bc1560217f1623f182c4bc5d54aa8f7ee0a1df8807988f3538b2921d2d03a",
}
SHARE = Path("opt/decoders/root/usr/share")
COMMON = SHARE / "common-licenses"
LINKS = {
    COMMON / "GFDL": "GFDL-1.3",
    COMMON / "GPL": "GPL-3",
    COMMON / "LGPL": "LGPL-3",
}


def _read(path: Path, digest: str | None = None) -> bytes:
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not info.st_size:
        raise ValueError("expected a non-empty regular file")
    data = path.read_bytes()
    if digest and hashlib.sha256(data).hexdigest() != digest:
        raise ValueError(f"wrong SHA256 for {path.name}")
    return data


def _verified(root: Path, arch: str) -> dict[Path, bytes]:
    index = _read(root / f"{arch}.sha256", INDEXES[arch])
    hashes = {}
    for line in index.decode("ascii").splitlines():
        digest, name = line.split("  ./")
        path = Path(name)
        if (
            not re.fullmatch("[a-f0-9]{64}", digest)
            or path.is_absolute()
            or ".." in path.parts
            or str(path) != name
            or path in hashes
            or path in LINKS
        ):
            raise ValueError("invalid notice index")
        hashes[path] = digest
    links = "".join(f"./{path} -> {target}\n" for path, target in LINKS.items())
    if _read(root / f"{arch}.links") != links.encode():
        raise ValueError("wrong link inventory")

    # Never follow a link, even one pointing inside the tree. Use the already
    # authenticated bytes of its named target instead.
    base = root / arch
    dirs = {parent for path in hashes for parent in path.parents}
    pending = [Path()]
    files = {}
    seen = set()
    while pending:
        folder = base / pending.pop()
        if not stat.S_ISDIR(folder.lstat().st_mode):
            raise ValueError("invalid notice directory")
        for child in folder.iterdir():
            path = child.relative_to(base)
            if path in dirs:
                pending.append(path)
            elif path in LINKS and child.is_symlink() and os.readlink(child) == LINKS[path]:
                seen.add(path)
            elif path in hashes:
                files[path] = _read(child, hashes[path])
            else:
                raise ValueError("unexpected notice or link")
    if (
        files.keys() != hashes.keys()
        or seen != LINKS.keys()
        or any(COMMON / name not in files for name in LINKS.values())
    ):
        raise ValueError("incomplete notice tree")
    return files


def _unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate manifest field")
    return result


def _packages(raw: bytes) -> dict:
    data = json.loads(raw, object_pairs_hook=_unique)
    packages = data["packages"]
    if (
        type(data["format"]) is not int
        or data["format"] != 1
        or data["layout"] != "/opt/decoders"
        or set(packages) != {"archive", *INDEXES}
    ):
        raise ValueError("invalid package manifest")
    # The public inventory omits free-text rebuild notes. Compare every
    # binary and source version, not the embedded program metadata.
    for arch in INDEXES:
        for name, row in packages[arch].items():
            if not re.fullmatch(r"[a-z0-9][a-z0-9.+-]*", name):
                raise ValueError("invalid package name")
            row.pop("note", None)
    return packages


def _project(root: Path, arch: str, packages: dict) -> dict[Path, tuple[bytes, bytes]]:
    files = _verified(root, arch)
    if _packages(files[Path("opt/decoders/manifest.json")]) != packages:
        raise ValueError("package versions or sources differ from the notice export")
    notices = {SHARE / "doc" / name / "copyright" for name in packages[arch]}
    if not notices or notices != {p for p in files if p.name == "copyright"}:
        raise ValueError("package coverage mismatch")

    # Include the complete shared set. Some notices cite the directory rather
    # than individual files. Label aliases without duplicating their contents.
    common = bytearray()
    for path in sorted(files):
        if path.parent == COMMON:
            common.extend(f"\n\n--- /usr/share/common-licenses/{path.name} ---\n".encode())
            for link, target in LINKS.items():
                if target == path.name:
                    common.extend(f"{link.name} -> {target}\n".encode())
            common.extend(files[path])
    appendix = bytes(common)
    return {
        Path(arch) / path.parent.name / "copyright": (files[path], appendix) for path in notices
    }


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument(
        "--output", type=Path, required=True, help="staging directory without architecture folders"
    )
    args = parser.parse_args(argv)
    try:
        if args.root.is_symlink() or args.output.is_symlink():
            raise ValueError("expected real directories")
        packages = _packages(_read(args.manifest))
        staged = {}
        for arch in INDEXES:
            staged.update(_project(args.root, arch, packages))
            if os.path.lexists(args.output / arch):
                raise ValueError("architecture directory already exists")
        args.output.mkdir(exist_ok=True)
        for arch in INDEXES:
            (args.output / arch).mkdir()
        for path, content in sorted(staged.items()):
            dest = args.output / path
            dest.parent.mkdir()
            with dest.open("xb") as out:
                out.writelines(content)
    except ValueError as exc:
        parser.exit(1, f"package notices: {exc}\n")
    except OSError, KeyError, AttributeError, TypeError:
        parser.exit(1, "invalid or missing notice input or output\n")
    print(f"staged {len(staged)} package notices")


if __name__ == "__main__":
    main()
