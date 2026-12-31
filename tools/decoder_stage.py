"""Plan decoder source publication offline, or collect an independently approved plan."""

import argparse
import contextlib
import hashlib
import json
import subprocess
import sys
from pathlib import Path

from tools import decoder_sources as sources

ADAPTERS = {"build_dsd_pool.py", "build_voice.py", "dsd-pool.cpp", "fme.c", "neo.c"}


def selection(root: Path, inputs: Path | None, binaries: dict, programs: set[str]):
    """Select only named inputs. Never recursively copy a staging or package tree."""
    upstream = json.loads((root / "upstream.json").read_bytes(), object_pairs_hook=sources.unique)
    notices = json.loads(
        (root / "notices/notice-inputs.json").read_bytes(), object_pairs_hook=sources.unique
    )
    build = root / "build"
    checksums = build / "decoder-build.sha256"
    paths = {checksums.name: checksums}
    common = {checksums.name: sources.digest(checksums)}
    patches = {}
    for line in checksums.read_text().splitlines():
        sha, filename = line.split()
        sources.checked(filename, sources.FILE)
        if filename in paths:
            raise ValueError("duplicate build input")
        folder = Path("tools") if filename in ADAPTERS else build
        paths[filename] = folder / filename
        (patches if filename.endswith(".patch") else common)[filename] = sha
    if "decoder-build.md" not in common:
        raise ValueError("missing build instructions")

    components = {}
    for name in sorted(programs | {"bundle"}):
        component = components[name] = {
            "sources": {},
            "build": common,
            "patches": {},
            "notices": {},
            "ubuntu": upstream["ubuntu"].get(name, []),
        }
        for filename, row in upstream["archives"].items():
            if name not in row["components"]:
                continue
            folder = "trimmed" if filename in sources.TRIMMED else "upstream"
            component["sources"][filename] = sources.TRIMMED.get(filename, row["sha256"])
            if inputs:
                paths[filename] = inputs / folder / filename
        if name in sources.VOICE:
            component["patches"]["fme-dstar-header.patch"] = patches["fme-dstar-header.patch"]
        if name == "tetrapol_dump":
            component["patches"]["tetrapol.patch"] = patches["tetrapol.patch"]
        if name == "bundle":
            component["patches"] = patches
        if name == "dsd-pool":
            component["sources"]["dsd-pool.cpp"] = common["dsd-pool.cpp"]
        if name == "satframe":
            component["sources"]["satframe.cpp"] = common["satframe.cpp"]
        for group in ("local", "external"):
            for filename, sha in notices[name][group].items():
                if filename in component["notices"]:
                    raise ValueError("duplicate notice")
                component["notices"][filename] = sha
                if group == "local":
                    paths[filename] = root / "notices" / filename
                elif inputs:
                    paths[filename] = inputs / "external" / filename

    if inputs:
        for key in binaries:
            arch, package = key.split("/")
            folder = inputs / arch / package
            path = folder / "copyright"
            if (
                folder.parent.is_symlink()
                or folder.is_symlink()
                or path.is_symlink()
                or not path.is_file()
            ):
                raise ValueError(f"missing package notice: {key}")
            filename = f"{arch}-{package}-copyright"
            if filename in paths:
                raise ValueError("duplicate package notice")
            paths[filename] = path
            components["bundle"]["notices"][filename] = sources.digest(path)
    files = sources.approved({"components": components}, programs, set())
    for filename, path in paths.items():
        if path.is_symlink() or not path.is_file() or not path.stat().st_size:
            raise ValueError(f"missing input: {filename}")
        if sources.digest(path) != files[filename]:
            raise ValueError(f"wrong SHA256: {filename}")
    return components, paths


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path)
    parser.add_argument("--metadata", type=Path, default=Path("deploy/decoder-sources"))
    parser.add_argument(
        "--inputs", type=Path, help="upstream, trimmed, external, amd64 and arm64 directories"
    )
    parser.add_argument("--approved-sha256", help="independently reviewed complete plan digest")
    parser.add_argument(
        "--output", type=Path, help="new release directory (requires approval and inputs)"
    )
    args = parser.parse_args()
    if (args.output is not None) != (args.approved_sha256 is not None) or (
        args.output and not args.inputs
    ):
        parser.error("collection needs inputs, approval and output together")
    try:
        raw = args.manifest.read_bytes()
        with contextlib.redirect_stdout(sys.stderr):
            binaries, programs, gaps = sources.inventory(
                json.loads(raw, object_pairs_hook=sources.unique)
            )
        if gaps or not programs:
            raise ValueError("incomplete inventory")
        components, paths = selection(args.metadata, args.inputs, binaries, set(programs))
        manifest_sha = hashlib.sha256(raw).hexdigest()
        lock = {"manifest_sha256": manifest_sha, "components": components}
        plan = (json.dumps(lock, indent=2, sort_keys=True) + "\n").encode()
        if not args.output:
            if not args.inputs:
                print(
                    "metadata only: no staged archives or package notices checked", file=sys.stderr
                )
            sys.stdout.buffer.write(plan)
            return 0
        if hashlib.sha256(plan).hexdigest() != args.approved_sha256:
            raise ValueError("selection differs from approved plan")
        sources.collect(lock, paths.__getitem__, args.output, manifest_sha, binaries, programs)
    except ValueError as exc:
        print(exc, file=sys.stderr)
        return 1
    except AttributeError, KeyError, TypeError, OSError, subprocess.SubprocessError:
        print("invalid staging inputs or source retrieval failed", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
