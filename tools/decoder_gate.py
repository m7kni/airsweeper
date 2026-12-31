"""Check a reviewed decoder set offline. No pulls, starts, rebuilds or publication.

Use a trusted checkout and local Docker daemon with both children already loaded
by digest. Supply the unmodified registry index bytes and the exact decoder-stage
output directory. Obtain both approvals independently, not from the files being
checked. A pass binds selected payload hashes to the reviewed source inventory;
it is not a reproducible build or a licence decision.
"""

import argparse
import json
import re
import subprocess
import sys
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory

from tools import decoder_sources as sources
from tools import decoder_stage

METADATA = Path("deploy/decoder-sources")
# Pins for set 20261231-7. Never accept replacement pins from the caller.
INDEX = "afeacfe3e3959fdc56442bbed45ee92650915dc00d4340d58626da1ee5a74528"
CHILDREN = {
    "amd64": "fcf2f05b1d9b9cc36707493992f217ac104b2bc53d62f62fe2729cef0f3be212",
    "arm64": "8484c0fabe768e6fd47869ed2808ce01f206912f29dca843a057d681b6001266",
}
FONT_SHA256 = "7984aafeaf437899ce89b251d2875fc5048cb7d290152eac070239cca7ff726c"
MANIFEST = "816221506e3df39dad9a1cae6f121e91283aaae693e5d8b165aec717fc095e4b"
MEDIA = {
    "application/vnd.oci.image.index.v1+json": "application/vnd.oci.image.manifest.v1+json",
    "application/vnd.docker.distribution.manifest.list.v2+json": "application/vnd.docker.distribution.manifest.v2+json",
}


def _check_index(raw: bytes) -> None:
    if sha256(raw).hexdigest() != INDEX:
        raise ValueError
    data = json.loads(raw, object_pairs_hook=sources.unique)
    media = MEDIA[data["mediaType"]]
    children = data["manifests"]
    if data["schemaVersion"] != 2 or len(children) != len(CHILDREN):
        raise ValueError
    remaining = CHILDREN.copy()
    for row in children:
        platform = row["platform"]
        arch = platform["architecture"]
        if (
            platform["os"] != "linux"
            or row["mediaType"] != media
            or row["digest"] != "sha256:" + remaining.pop(arch)
        ):
            raise ValueError


def _entries(folder: Path, names: set[str], *, directories: bool = False) -> None:
    if folder.is_symlink() or {p.name for p in folder.iterdir()} != names:
        raise ValueError
    for name in names:
        path = folder / name
        if path.is_symlink() or not (path.is_dir() if directories else path.is_file()):
            raise ValueError


def _ubuntu(root: Path, ubuntu: dict, wanted: set[str]) -> None:
    if ubuntu.keys() != wanted:
        raise ValueError
    _entries(root, wanted, directories=True)
    for key, artifacts in ubuntu.items():
        if len(artifacts) < 2 or sum(name.endswith(".dsc") for name in artifacts) != 1:
            raise ValueError
        _entries(root / key, set(artifacts))
        for name, info in artifacts.items():
            path = root / key / sources.checked(name, sources.FILE)
            folder = rf"pool/(main|restricted|universe|multiverse)/{sources.NAME}/{sources.NAME}"
            sources.checked(
                info["url"], re.escape(sources.ARCHIVE) + folder + "/" + re.escape(name)
            )
            if (
                set(info) != {"url", "size", "sha256"}
                or type(info["size"]) is not int
                or info["size"] <= 0
                or path.stat().st_size != info["size"]
                or sources.digest(path) != info["sha256"]
            ):
                raise ValueError


def _release(root: Path, manifest: Path, approval: str, index_sha: str) -> None:
    if root.is_symlink() or {p.name for p in root.iterdir()} != {"index.json", "inputs", "ubuntu"}:
        raise ValueError
    index = root / "index.json"
    if index.is_symlink() or not index.is_file():
        raise ValueError
    raw = index.read_bytes()
    if sha256(raw).hexdigest() != index_sha:
        raise ValueError
    data = json.loads(raw, object_pairs_hook=sources.unique)
    binaries, programs, gaps = sources.inventory(
        json.loads(manifest.read_bytes(), object_pairs_hook=sources.unique)
    )
    if gaps or not programs:
        raise ValueError
    components, _ = decoder_stage.selection(METADATA, None, binaries, set(programs))
    inputs = root / "inputs"
    # Package notices are the only selection hashes taken from staged files.
    # Check their names before reading them and bind them to the approved plan.
    wanted = {row["source"] for row in binaries.values()}
    files = sources.approved({"components": components}, set(programs), wanted)
    notices = {key.replace("/", "-") + "-copyright" for key in binaries}
    _entries(inputs, set(files) | notices)
    for name in notices:
        components["bundle"]["notices"][name] = sources.digest(inputs / name)
    lock = {"manifest_sha256": MANIFEST, "components": components}
    plan = (json.dumps(lock, sort_keys=True, indent=2) + "\n").encode()
    if sha256(plan).hexdigest() != approval or data != {
        **lock,
        "packages": binaries,
        "program_sha256": programs,
        "ubuntu": data["ubuntu"],
    }:
        raise ValueError
    for name, expected in sources.approved(lock, set(programs), wanted).items():
        if not (inputs / name).stat().st_size or sources.digest(inputs / name) != expected:
            raise ValueError
    _ubuntu(root / "ubuntu", data["ubuntu"], wanted)


def _run(*args: str) -> bytes:
    return subprocess.run(
        args, check=True, capture_output=True, stdin=subprocess.DEVNULL, timeout=1200
    ).stdout


def _check_font(opt: Path) -> None:
    # The executable inventory does not cover SatDump's retained Roboto Medium.
    folder = opt
    for part in Path("decoders/root/usr/share/satdump/resources/fonts").parts:
        folder /= part
        if folder.is_symlink() or not folder.is_dir():
            raise ValueError
    _entries(folder, {"font.ttf"})
    if sources.digest(folder / "font.ttf") != FONT_SHA256:
        raise ValueError


def _payload(repository: str, arch: str, child: str, manifest: Path) -> None:
    with TemporaryDirectory() as tmp:
        opt = Path(tmp) / "opt"
        opt.mkdir()
        container = (
            _run(
                "docker",
                "create",
                "--pull=never",
                "--network=none",
                "--entrypoint=/bin/false",
                f"--platform=linux/{arch}",
                f"{repository}@sha256:{child}",
            )
            .decode()
            .strip()
        )
        sources.checked(container, sources.SHA)
        try:
            _run("docker", "cp", f"{container}:/opt/decoders", str(opt))
        finally:
            _run("docker", "rm", "-v", container)
        _check_font(opt)
        _run(
            sys.executable,
            "-m",
            "tools.decoder_payload",
            "--manifest",
            str(manifest),
            "--image-root",
            tmp,
            "--arch",
            arch,
        )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False, exit_on_error=False)
    parser.add_argument("repository", help="local Docker repository without a tag or digest")
    parser.add_argument("raw_index", type=Path)
    parser.add_argument("release", type=Path)
    parser.add_argument("--approved-sha256", help="reviewed decoder-stage plan SHA256")
    parser.add_argument("--approved-index-sha256", help="reviewed release index.json SHA256")
    step = "arguments"
    try:
        args = parser.parse_args(argv)
        step = "approval"
        sources.checked(args.approved_sha256, sources.SHA)
        sources.checked(args.approved_index_sha256, sources.SHA)
        step = "image index"
        sources.checked(
            args.repository, r"[a-z0-9][a-z0-9._-]*(?::[0-9]+)?(?:/[a-z0-9][a-z0-9._-]*)+"
        )
        _check_index(args.raw_index.read_bytes())
        with TemporaryDirectory() as tmp:
            step = "inventory"
            manifest = Path(tmp) / "manifest.json"
            manifest.write_bytes(
                _run(
                    sys.executable, "-m", "tools.decoder_manifest", str(METADATA / "manifest.toml")
                )
            )
            if sources.digest(manifest) != MANIFEST:
                raise ValueError
            step = "source release"
            _release(args.release, manifest, args.approved_sha256, args.approved_index_sha256)
            for arch, child in CHILDREN.items():
                step = f"{arch} payload"
                _payload(args.repository, arch, child, manifest)
    except (
        argparse.ArgumentError,
        AttributeError,
        KeyError,
        OSError,
        TypeError,
        ValueError,
        subprocess.SubprocessError,
    ):
        print(f"Decoder gate failed: {step}", file=sys.stderr)
        return 1
    print(
        f"Verified amd64 and arm64 for sha256:{INDEX} against source index {args.approved_index_sha256}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
