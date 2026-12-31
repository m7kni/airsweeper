"""Stage decoder sources from a reviewed release inventory, without running build inputs."""

import argparse
import hashlib
import json
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable
from email.parser import Parser
from pathlib import Path

ARCHIVE = "https://snapshot.ubuntu.com/ubuntu/20261224T000000Z/"
SUITES = ("resolute", "resolute-updates", "resolute-security")
NAME = r"[a-z0-9][a-z0-9.+-]*"
VERSION = r"[0-9][a-zA-Z0-9.:+~-]*"
FILE = r"[a-zA-Z0-9][a-zA-Z0-9.+_~-]*"
SHA = r"[a-f0-9]{64}"
EXCLUDED = {"dsd-neo", "ardopcf"}
VOICE = {"dsd-fme", "dsd-fme-neo", "dsd-pool"}
TRIMMED = {
    "mbeneo.tgz": "6db1ed930382d3a6c38895060f15fe6ab415af13b8d7b6d6269759750f2ea4f1",
    "satdump.tgz": "4e01cd47442374d4bb728063a4574fbc802ff20ffc9fd53e338765ca3396d59d",
}
# Reject known excluded archives even if renamed or filed as a different input.
WITHHELD = {
    "51fe82b8bb4b8fd6abd17ef463008feb6e82943a7bfe0466b0b6ca15b14d4603",  # retained font.ttf
    "cf845e1095d96020b5a36959e76f34336a27b147cfddba7fd308dfcc3e52280f",  # ardop
    "bc62b64672880555ca6e714068fa3efdf21df581e20fe000c65f1697fd6088f6",  # mbeneo
    "a9be4fb45ea71b35a09c3c9a2ca206f89555097d950ee85ac41803cd46c03fd0",  # SatDump
}
# The two c7b4bc9a builds configured with ENABLE_OPENSSL=OFF.
RTL = {
    "amd64": "374027624da257adf29175bb260e3a630b5b9a2ba777b225f9439515db87b02e",
    "arm64": "94927052535c9e581a486e554e1ec8198b91460da3df7d4f00a27b049b856785",
}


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
        if name in EXCLUDED or row["result"] != "candidate" or not row["path"]:
            raise ValueError("unexpected program selection")
        for arch in ("amd64", "arm64"):
            if not re.fullmatch(SHA, row.get("sha256_" + arch, "")):
                gaps.append(f"{name}: missing {arch} digest")
        programs[name] = {arch: row.get("sha256_" + arch) for arch in ("amd64", "arm64")}
    if "rtl_433" in programs and programs["rtl_433"] != RTL:
        raise ValueError("expected OpenSSL-free rtl_433")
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
    if {"ardop.tgz", "dsd-neo.tgz"}.intersection(files) or WITHHELD.intersection(files.values()):
        raise ValueError("excluded source")
    if (
        "dsd-pool" in programs
        and components["dsd-pool"]["sources"].get("dsd-pool.cpp")
        != "a13c4b14d2c8b5a215bb7a6fb5d5e8a8370f28abe739f6a3eeda79f8bca61ef5"
    ):
        raise ValueError("missing matching dsd-pool wrapper")
    for archive, required in (
        ("mbeneo.tgz", {"dsd-fme-neo", "dsd-pool"}),
        ("satdump.tgz", {"satdump", "satframe"}),
    ):
        if (archive in files and files[archive] != TRIMMED[archive]) or any(
            components[name]["sources"].get(archive) != TRIMMED[archive]
            for name in programs & required
        ):
            raise ValueError(f"missing trimmed {archive}")
    for name in VOICE & programs:
        if (
            components[name]["patches"].get("fme-dstar-header.patch")
            != "cefd67f5fc6c6a5f2058f6182990ce1c74205c6c364ae57b90b1073b9d5dcefd"
        ):
            raise ValueError("missing D-STAR patch")
    if (
        "rtl_433" in programs
        and components["rtl_433"]["sources"].get("rtl433.tgz")
        != "909769e8ef5ceb33b1346cb8d36daa40ac029c74c8fd50cd234ed5d44118c6dd"
    ):
        raise ValueError("wrong rtl_433 source")
    return files


def collect(
    lock: dict,
    locate: Callable[[str], Path],
    output: Path,
    manifest_sha: str,
    binaries: dict,
    programs: dict,
) -> None:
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
            src = locate(filename)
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
        lock = json.loads(args.approval.read_bytes(), object_pairs_hook=unique)
        collect(
            lock,
            args.approval.parent.joinpath,
            args.output,
            hashlib.sha256(raw).hexdigest(),
            binaries,
            programs,
        )
    except ValueError as exc:
        print(exc, file=sys.stderr)
        return 1
    except AttributeError, KeyError, TypeError, OSError, subprocess.SubprocessError:
        print("invalid inputs or source retrieval failed", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
