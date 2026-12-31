"""Prepare only mbeneo.tgz and satdump.tgz from a verified upstream staging area.

Use the reviewed upstream lock, not a file supplied with the archives. Save stdout
with the approval evidence: it records original and replacement hashes and every
omitted file. The build still needs the separate CMake edit for mbelib-neo.
"""

import argparse
import gzip
import hashlib
import io
import json
import sys
import tarfile
import tempfile
import zlib
from pathlib import Path

EXCLUSIONS = {
    "mbeneo.tgz": ("src/tetra",),
    "satdump.tgz": ("resources/fonts", "resources/themes", "resources/icon.png"),
}
SATDUMP_FONT = "resources/fonts/font.ttf"
FONT_SUFFIXES = (".ttf", ".otf", ".ttc", ".otc", ".woff", ".woff2", ".eot", ".bdf", ".pcf")


def unique(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("duplicate lock field")
    return fields


def repack(source: tarfile.TarFile, target: tarfile.TarFile, name: str) -> list[str]:
    root = None
    seen = set()
    directories = set()
    files = set()
    omitted = []
    for member in source:
        parts = member.name.split("/")
        if root is None:
            root = parts[0]
        relative = "/".join(parts[1:])
        if (
            parts[0] != root
            or any(part in {"", ".", ".."} for part in parts)
            or not member.name.isprintable()
            or "\\" in member.name
            or ":" in member.name
            or relative in seen
            or (member.isfile() and relative in directories)
            or member.type not in (tarfile.REGTYPE, tarfile.DIRTYPE)
            or member.sparse is not None
            or member.size < 0
            or (member.isdir() and member.size)
            or (not relative and not member.isdir())
        ):
            raise ValueError(f"unsafe archive member in {name}")
        seen.add(relative)
        for i in range(2, len(parts)):
            parent = "/".join(parts[1:i])
            if parent in files:
                raise ValueError(f"file used as directory in {name}")
            directories.add(parent)
        if member.isfile():
            files.add(relative)
        if any(relative == path or relative.startswith(path + "/") for path in EXCLUSIONS[name]):
            if member.isfile():
                omitted.append(relative)
            continue
        if name == "satdump.tgz" and relative.lower().endswith(FONT_SUFFIXES):
            raise ValueError(f"unexpected font in {name}")
        # Rebuild headers rather than carrying arbitrary PAX metadata into the release.
        clean = tarfile.TarInfo(member.name)
        clean.type = member.type
        clean.size = member.size
        clean.mode = member.mode & 0o777
        target.addfile(clean, source.extractfile(member) if member.isfile() else None)
    if not all(any(p == x or p.startswith(x + "/") for p in omitted) for x in EXCLUSIONS[name]):
        raise ValueError(f"expected exclusions missing in {name}")
    if name == "satdump.tgz" and SATDUMP_FONT not in omitted:
        raise ValueError("missing SatDump font")
    return sorted(omitted)


def trim(inputs: Path, output: Path, pins: dict) -> dict:
    if output.exists() or output.is_symlink():
        raise ValueError("output must not exist")
    report = {}
    with tempfile.TemporaryDirectory(dir=output.parent) as tmp:
        folder = Path(tmp) / "trimmed"
        folder.mkdir()
        for name in EXCLUSIONS:
            path = inputs / name
            if path.is_symlink() or not path.is_file():
                raise ValueError(f"missing source: {name}")
            # Parse exactly the bytes checked, even if the staging file changes.
            with path.open("rb") as stream:
                raw = stream.read(256 * 1024 * 1024 + 1)
            if len(raw) > 256 * 1024 * 1024:
                raise ValueError(f"oversize source: {name}")
            digest = hashlib.sha256(raw).hexdigest()
            if digest != pins[name]["sha256"]:
                raise ValueError(f"wrong SHA256: {name}")
            dest = folder / name
            with (
                tarfile.open(fileobj=io.BytesIO(raw), mode="r:gz") as source,
                dest.open("xb") as out,
                gzip.GzipFile(filename="", fileobj=out, mode="wb", mtime=0, compresslevel=6) as gz,
                tarfile.open(fileobj=gz, mode="w") as target,
            ):
                omitted = repack(source, target, name)
            with dest.open("rb") as result:
                report[name] = {
                    "upstream_sha256": digest,
                    "sha256": hashlib.file_digest(result, "sha256").hexdigest(),
                    "omitted": omitted,
                }
        folder.rename(output)
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("inputs", type=Path)
    parser.add_argument("output", type=Path, help="new directory for the two public sources")
    parser.add_argument("--lock", type=Path, default=Path("deploy/decoder-sources/upstream.json"))
    args = parser.parse_args()
    try:
        pins = json.loads(args.lock.read_bytes(), object_pairs_hook=unique)["archives"]
        report = trim(args.inputs, args.output, pins)
    except ValueError as exc:
        print(exc, file=sys.stderr)
        return 1
    except KeyError, TypeError, OSError, EOFError, tarfile.TarError, zlib.error:
        print("invalid lock or source archive, or output unavailable", file=sys.stderr)
        return 1
    print(json.dumps(report, sort_keys=True, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
