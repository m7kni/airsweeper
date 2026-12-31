"""Stage decoder sources from a reviewed release inventory, without running build inputs."""

import argparse
import hashlib
import json
import re
import shutil
import subprocess
import sys
import tempfile
from email.parser import Parser
from pathlib import Path

ARCHIVE = "https://snapshot.ubuntu.com/ubuntu/20261224T000000Z/"
SUITES = ("resolute", "resolute-updates", "resolute-security")
NAME = r"[a-z0-9][a-z0-9.+-]*"
VERSION = r"[0-9][a-zA-Z0-9.:+~-]*"
FILE = r"[a-zA-Z0-9][a-zA-Z0-9.+_~-]*"
SHA = r"[a-f0-9]{64}"


def checked(value, pattern: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(pattern, value):
        raise ValueError("invalid identifier, version or digest")
    return value


def unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate JSON field")
    return result


def digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def inventory(data: dict) -> tuple[dict, dict, list[str]]:
    packages = data["packages"]
    if (
        data["format"] != 1
        or set(packages) != {"archive", "amd64", "arm64"}
        or packages["archive"] != f"{ARCHIVE} ({', '.join(SUITES)})"
    ):
        raise ValueError("unexpected format, architectures or snapshot")
    binaries = {}
    gaps = []
    for arch in ("amd64", "arm64"):
        if not packages[arch]:
            raise ValueError("empty package inventory")
        for name, row in packages[arch].items():
            key = f"{arch}/{checked(name, NAME)}"
            if not row.get("source") or not row.get("source_version") or "upstream" in row:
                gaps.append(f"{key}: missing packaging source")
                continue
            source = checked(row["source"], NAME) + "=" + checked(row["source_version"], VERSION)
            binaries[key] = {"version": checked(row["version"], VERSION), "source": source}
            if row.get("note"):
                print(f"{key}: check build changes")
    programs = {}
    for name, row in data["programs"].items():
        checked(name, FILE)
        if (
            row["result"] == "left out"
            and row["path"] is None
            and not any(k.startswith("sha256_") for k in row)
        ):
            continue
        if name == "dsd-neo" or row["result"] != "candidate" or not row["path"]:
            raise ValueError("unexpected program selection")
        for arch in ("amd64", "arm64"):
            if not re.fullmatch(SHA, row.get("sha256_" + arch, "")):
                gaps.append(f"{name}: missing {arch} digest")
        programs[name] = {arch: row.get("sha256_" + arch) for arch in ("amd64", "arm64")}
    print(
        f"{len(binaries)} binary records, {len({r['source'] for r in binaries.values()})} Ubuntu sources, {len(programs)} programs"
    )
    return binaries, programs, gaps


def run(args: list[str]) -> str:
    return subprocess.run(
        args, check=True, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, timeout=1200
    ).stdout


def ubuntu_sources(work: Path, wanted: set[str]) -> dict:
    # Fresh lists, no fallback to a current mirror or stale local indices.
    sources = work / "snapshot.sources"
    sources.write_text(
        f"Types: deb-src\nURIs: {ARCHIVE}\nSuites: {' '.join(SUITES)}\nComponents: main restricted universe multiverse\nSigned-By: /usr/share/keyrings/ubuntu-archive-keyring.gpg\nCheck-Valid-Until: no\n"
    )
    lists = work / "lists"
    (lists / "partial").mkdir(parents=True)
    opts = [
        "-o",
        f"Dir::Etc::sourcelist={sources}",
        "-o",
        "Dir::Etc::sourceparts=-",
        "-o",
        f"Dir::State::lists={lists}",
        "-o",
        "Dir::Cache::pkgcache=",
        "-o",
        "Dir::Cache::srcpkgcache=",
    ]
    run(["apt-get", *opts, "--error-on=any", "update"])
    names = sorted({key.split("=")[0] for key in wanted})
    records = run(["apt-cache", *opts, "--only-source", "showsrc", *names])
    found = {}
    for block in records.strip().split("\n\n"):
        record = Parser().parsestr(block, headersonly=True)
        key = f"{record['Package']}={record['Version']}"
        if key not in wanted:
            continue
        folder = checked(
            record["Directory"], rf"pool/(main|restricted|universe|multiverse)/{NAME}/{NAME}"
        )
        files = {}
        for line in record["Checksums-Sha256"].strip().splitlines():
            sha, size, name = line.split()
            checked(name, FILE)
            files[name] = {
                "sha256": checked(sha, SHA),
                "size": int(size),
                "url": ARCHIVE + folder + "/" + name,
            }
        if len(files) < 2 or sum(name.endswith(".dsc") for name in files) != 1:
            raise ValueError(f"incomplete Ubuntu source: {key}")
        if found.setdefault(key, files) != files:
            raise ValueError(f"ambiguous Ubuntu source: {key}")
    if missing := wanted - found.keys():
        raise ValueError("missing Ubuntu sources: " + ", ".join(sorted(missing)))
    return found


def approved(lock: dict, programs: set[str], wanted: set[str]) -> dict:
    components = lock["components"]
    if set(components) != programs | {"bundle"} or "bundle" in programs:
        raise ValueError("need exact program approvals and bundle inputs")
    files = {}
    for name, component in components.items():
        if set(component) != {"sources", "build", "patches", "notices", "ubuntu"}:
            raise ValueError(f"incomplete approval: {name}")
        ubuntu = component["ubuntu"]
        if not isinstance(ubuntu, list):
            raise TypeError("expected Ubuntu source list")
        for key in ubuntu:
            wanted.add(checked(key, rf"{NAME}={VERSION}"))
        if name != "bundle" and not (ubuntu or component["sources"]):
            raise ValueError(f"missing source: {name}")
        for role in ("sources", "build", "patches", "notices"):
            entries = component[role]
            if not isinstance(entries, dict) or (role in ("build", "notices") and not entries):
                raise ValueError(f"missing {role}: {name}")
            for filename, sha in entries.items():
                checked(filename, FILE)
                if files.setdefault(filename, checked(sha, SHA)) != sha:
                    raise ValueError("conflicting input hashes")
    # The wrapper in this bundle predates the one in the current tree (74508e88).
    if (
        "dsd-pool" in programs
        and components["dsd-pool"]["sources"].get("dsd-pool.cpp")
        != "d7719aaee758841f64f835284b20639cc69e1ec99fe6998f3c1ee5657031a99f"
    ):
        raise ValueError("missing matching dsd-pool wrapper")
    return files


def collect(
    lockfile: Path, output: Path, manifest_sha: str, binaries: dict, programs: dict
) -> None:
    lock = json.loads(lockfile.read_bytes(), object_pairs_hook=unique)
    if lock["manifest_sha256"] != manifest_sha:
        raise ValueError("approval does not match inventory")
    wanted = {row["source"] for row in binaries.values()}
    files = approved(lock, set(programs), wanted)
    if output.exists() or output.is_symlink():
        raise ValueError("output must not exist")
    with tempfile.TemporaryDirectory(dir=output.parent) as tmp:
        work = Path(tmp).resolve()
        stage = work / "release"
        inputs = stage / "inputs"
        inputs.mkdir(parents=True)
        for filename, sha in files.items():
            src = lockfile.parent / filename
            if src.is_symlink() or not src.is_file() or not src.stat().st_size:
                raise ValueError(f"missing input: {filename}")
            shutil.copyfile(src, inputs / filename)
            if digest(inputs / filename) != sha:
                raise ValueError(f"wrong SHA256: {filename}")
        ubuntu = ubuntu_sources(work, wanted)
        for key, artifacts in ubuntu.items():
            folder = stage / "ubuntu" / key
            folder.mkdir(parents=True)
            for filename, info in artifacts.items():
                target = folder / filename
                run(
                    [
                        "curl",
                        "-q",
                        "--fail",
                        "--silent",
                        "--location",
                        "--proto",
                        "=https",
                        "--output",
                        str(target),
                        info["url"],
                    ]
                )
                if target.stat().st_size != info["size"] or digest(target) != info["sha256"]:
                    raise ValueError(f"wrong size or SHA256: {filename}")
        index = {
            "manifest_sha256": manifest_sha,
            "components": lock["components"],
            "program_sha256": programs,
            "packages": binaries,
            "ubuntu": ubuntu,
        }
        (stage / "index.json").write_text(json.dumps(index, sort_keys=True, indent=2) + "\n")
        stage.rename(output)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path)
    parser.add_argument("approval", type=Path, nargs="?")
    parser.add_argument("output", type=Path, nargs="?")
    args = parser.parse_args()
    try:
        raw = args.manifest.read_bytes()
        binaries, programs, gaps = inventory(json.loads(raw, object_pairs_hook=unique))
        if not args.approval:
            gaps.extend(f"{name}: needs approval" for name in sorted(set(programs) | {"bundle"}))
        if gaps:
            print(*gaps, sep="\n", file=sys.stderr)
            return 1
        if not args.output:
            parser.error("provide a new output directory")
        collect(args.approval, args.output, hashlib.sha256(raw).hexdigest(), binaries, programs)
    except ValueError as exc:
        print(exc, file=sys.stderr)
        return 1
    except AttributeError, KeyError, TypeError, OSError, subprocess.SubprocessError:
        print("invalid inputs or source retrieval failed", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
