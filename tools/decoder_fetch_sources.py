"""Fetch the public, non-package inputs for decoder_stage. Never run downloaded code."""

import argparse
import io
import json
import re
import sys
import tarfile
import tempfile
import zlib
from pathlib import Path

import httpx

from tools import decoder_sources as sources
from tools.decoder_upstream import archive_url, require_pffft

ROOT = Path(__file__).resolve().parents[1] / "deploy/decoder-sources"
RAW = r"https://raw\.githubusercontent\.com/(?:[\w.-]+/){3}[\w./-]+"
DEBIAN = r"https://deb\.debian\.org/debian/pool/main/s/satdump/satdump_[\w.+~-]+\.debian\.tar\.xz"
NOTICE_LIMIT = 8 * 1024 * 1024
SOURCE_LIMIT = 256 * 1024 * 1024


def _load(path: Path) -> dict:
    return json.loads(path.read_bytes(), object_pairs_hook=sources.unique)


def _download(client: httpx.Client, url: str, path: Path, limit: int) -> None:
    # Do not follow redirects or expand HTTP compression before checking the size.
    with client.stream("GET", url, headers={"Accept-Encoding": "identity"}) as response:
        response.raise_for_status()
        with path.open("xb") as stream:
            for block in response.iter_raw():
                if stream.tell() + len(block) > limit:
                    raise ValueError(f"oversize input: {path.name}")
                stream.write(block)


def _verify(path: Path, sha: str) -> None:
    if not path.stat().st_size or sources.digest(path) != sources.checked(sha, sources.SHA):
        raise ValueError(f"wrong SHA256: {path.name}")


def _notice(client: httpx.Client, row: dict, path: Path, sha: str) -> None:
    if "member" in row:
        url = sources.checked(row["url"], DEBIAN)
        _download(client, url, path, NOTICE_LIMIT)
        _verify(path, row["sha256"])
        with tarfile.open(fileobj=io.BytesIO(path.read_bytes()), mode="r:xz") as archive:
            member = archive.getmember(sources.checked(row["member"], "debian/copyright"))
            if not member.isfile() or not 0 < member.size <= NOTICE_LIMIT:
                raise ValueError("invalid copyright member")
            stream = archive.extractfile(member)
            if stream is None:
                raise ValueError("missing copyright member")
            with stream:
                path.write_bytes(stream.read())
    else:
        url = sources.checked(row["url"], RAW)
        _download(client, url, path, NOTICE_LIMIT)
        if "bytes" in row:
            start, end = row["bytes"]
            if not 0 <= start < end <= path.stat().st_size:
                raise ValueError("invalid notice range")
            data = path.read_bytes()[start:end]
            if row.get("join_cpp_strings"):
                data = re.sub(rb'"\s+"', b"", data) + b"\n"
            path.write_bytes(data)
    _verify(path, sha)


def _fetch(client: httpx.Client, work: Path) -> None:
    notices = _load(ROOT / "notices/notice-inputs.json")
    locations = _load(ROOT / "notices/external-notices.json")
    programs = notices.keys() - sources.EXCLUDED
    if "bundle" not in programs or len(programs) < 2:
        raise ValueError("missing decoder selection")
    archives = _load(ROOT / "upstream.json")["archives"]
    require_pffft(archives, programs)
    upstream = work / "upstream"
    upstream.mkdir()
    for name, row in archives.items():
        if not programs.intersection(row["components"]):
            continue
        url = archive_url(name, row["url"])
        path = upstream / sources.checked(name, sources.FILE)
        print(f"Fetching {name}", flush=True)
        _download(client, url, path, SOURCE_LIMIT)
        _verify(path, row["sha256"])

    if sources.TRIMMED:
        from tools.decoder_trim import trim

        trim(upstream, work / "trimmed", archives)
        for name, sha in sources.TRIMMED.items():
            _verify(work / "trimmed" / name, sha)
            # The original contains withheld files. Never expose it to the staging reader.
            (upstream / name).unlink()

    external = work / "external"
    external.mkdir()
    pins = {}
    for program in sorted(programs):
        for name, sha in notices[program]["external"].items():
            if pins.setdefault(name, sha) != sha:
                raise ValueError("conflicting notice pins")
    for name, sha in pins.items():
        row = locations[name]
        # The offline package notice collector supplies these from both architectures.
        if name in {"roboto-copyright", "satdump-CHANGES"} or (
            "{arch}" in row["url"] and row["url"].endswith(".deb")
        ):
            continue
        sources.checked(name, sources.FILE)
        print(f"Fetching {name}", flush=True)
        _notice(client, row, external / name, sha)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path, help="staging directory")
    output = parser.parse_args(argv).output
    try:
        if output.is_symlink():
            raise ValueError("invalid staging directory")
        output.mkdir(parents=True, exist_ok=True)
        with (
            tempfile.TemporaryDirectory(dir=output) as tmp,
            httpx.Client(timeout=60, trust_env=False, follow_redirects=False) as client,
        ):
            work = Path(tmp)
            _fetch(client, work)
            for folder in work.iterdir():
                target = output / folder.name
                if target.is_symlink():
                    raise ValueError("invalid staging subdirectory")
                target.mkdir(exist_ok=True)
                if any(
                    (target / path.name).exists(follow_symlinks=False) for path in folder.iterdir()
                ):
                    raise ValueError(f"existing input in {folder.name}")
            for folder in work.iterdir():
                paths = list(folder.iterdir())
                for path in paths:
                    (output / folder.name / path.name).hardlink_to(path)
                print(f"{folder.name}: {len(paths)} verified")
    except ValueError as exc:
        print(exc, file=sys.stderr)
        return 1
    except (
        AttributeError,
        KeyError,
        TypeError,
        OSError,
        EOFError,
        tarfile.TarError,
        zlib.error,
        httpx.HTTPError,
    ):
        print("invalid metadata, failed public download or unavailable output", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
