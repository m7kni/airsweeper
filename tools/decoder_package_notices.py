"""Stage runtime package notices from the offline 20261231-7 text export."""

import argparse
import hashlib
import json
import os
import re
import stat
from pathlib import Path

INDEXES = {
    "amd64": "52d469ce16e09cdec46406f4e6b15c25f072cfa7494fef061bd97a75a6af8950",
    "arm64": "c45204f34d85fbb76e35e4b93c20fe97dcc3b011b5e6155e911524c50cd7a1c4",
}
METADATA = Path(__file__).resolve().parents[1] / "deploy/decoder-sources/notices"
ORIGINALS = {"direwolf", "ffmpeg", "fldigi", "gnuradio", "js8call", "libcodec2-1.2", "libmp3lame0"}
SHARE = Path("opt/decoders/root/usr/share")
BUNDLE = SHARE / "doc/bundle-sources"
BUNDLE_NOTICES = {
    "roboto-copyright": BUNDLE / "roboto/copyright",
    "satdump-CHANGES": BUNDLE / "satdump/CHANGES",
}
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


def _pins() -> dict[str, str]:
    locations = json.loads(_read(METADATA / "external-notices.json"), object_pairs_hook=_unique)
    inputs = json.loads(_read(METADATA / "notice-inputs.json"), object_pairs_hook=_unique)
    required = set(BUNDLE_NOTICES)
    for name, row in locations.items():
        if name in BUNDLE_NOTICES or "{arch}" not in row["url"] or not row["url"].endswith(".deb"):
            continue
        package = name.removesuffix("-copyright")
        if (
            package not in ORIGINALS
            or name != f"{package}-copyright"
            or row["member"] != f"usr/share/doc/{package}/copyright"
            or row["sha256"].keys() != INDEXES.keys()
        ):
            raise ValueError("invalid package notice location")
        required.add(name)
    if required != {f"{package}-copyright" for package in ORIGINALS} | BUNDLE_NOTICES.keys():
        raise ValueError("incomplete package notice locations")
    pins = {}
    for name in sorted(required):
        hashes = {item["external"][name] for item in inputs.values() if name in item["external"]}
        if len(hashes) != 1 or not re.fullmatch("[a-f0-9]{64}", digest := hashes.pop()):
            raise ValueError(f"missing or conflicting pin for {name}")
        pins[name] = digest
    return pins


def _originals(
    staged: dict[Path, tuple[bytes, bytes]], bundle: dict[str, bytes], extra: Path | None
) -> dict[str, bytes]:
    # Moved executables can lack their own documentation directory. Only accept
    # another package's original if its entire file matches the notice pin.
    by_hash = {
        (path.parts[0], hashlib.sha256(data).hexdigest()): data
        for path, (data, _) in staged.items()
    }
    result = {}
    missing = []
    for name, digest in _pins().items():
        if name in BUNDLE_NOTICES:
            if hashlib.sha256(bundle[name]).hexdigest() != digest:
                raise ValueError(f"wrong bundle notice pin for {name}")
            result[name] = bundle[name]
            continue
        for arch in INDEXES:
            data = by_hash.get((arch, digest))
            if data is None:
                if extra is None:
                    missing.append(f"{arch}/{name}")
                    continue
                if extra.is_symlink() or (extra / arch).is_symlink():
                    raise ValueError("invalid originals directory")
                data = _read(extra / arch / name, digest)
            if result.setdefault(name, data) != data:
                raise ValueError(f"architecture mismatch for {name}")
    if missing:
        raise ValueError("supply --originals for " + ", ".join(missing))
    return result


def _project(
    root: Path, arch: str, packages: dict, bundle: dict[str, bytes]
) -> dict[Path, tuple[bytes, bytes]]:
    files = _verified(root, arch)
    if _packages(files[Path("opt/decoders/manifest.json")]) != packages:
        raise ValueError("package versions or sources differ from the notice export")
    for name, path in BUNDLE_NOTICES.items():
        if bundle.setdefault(name, files[path]) != files[path]:
            raise ValueError(f"architecture mismatch for {name}")
    notices = {SHARE / "doc" / name / "copyright" for name in packages[arch]}
    if not notices or notices != {
        p for p in files if p.name == "copyright" and p not in BUNDLE_NOTICES.values()
    }:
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
        "--originals", type=Path, help="additional extracted text files: <arch>/<package>-copyright"
    )
    parser.add_argument(
        "--output", type=Path, required=True, help="staging directory without architecture folders"
    )
    args = parser.parse_args(argv)
    try:
        if args.root.is_symlink() or args.output.is_symlink():
            raise ValueError("expected real directories")
        packages = _packages(_read(args.manifest))
        staged = {}
        bundle = {}
        for arch in INDEXES:
            staged.update(_project(args.root, arch, packages, bundle))
            if os.path.lexists(args.output / arch):
                raise ValueError("architecture directory already exists")
        originals = _originals(staged, bundle, args.originals)
        external = args.output / "external"
        if external.is_symlink() or any(os.path.lexists(external / name) for name in originals):
            raise ValueError("invalid or occupied external notice destination")
        args.output.mkdir(exist_ok=True)
        external.mkdir(exist_ok=True)
        for name, data in sorted(originals.items()):
            with (external / name).open("xb") as out:
                out.write(data)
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
    print(f"staged {len(staged)} package notices and {len(originals)} original notices")


if __name__ == "__main__":
    main()
