"""Print source and Ubuntu fields for review, not an approval.

With --output, stage the selected archives beside the future approval file for
decoder_sources.py. Do not unpack, build or run any of the downloads.
"""

import argparse
import hashlib
import json
import re
import sys
import tempfile
from pathlib import Path

import httpx

LOCK = Path(__file__).resolve().parents[1] / "deploy/decoder-sources/upstream.json"
ROBOTO = "fonts-roboto_0~20170802.orig.tar.xz"
ROBOTO_URL = f"https://deb.debian.org/debian/pool/main/f/fonts-roboto/{ROBOTO}"
# mbelib-neo's cmake/Pffft.cmake uses these tools/ci-dependency-pins.env values.
PFFFT_URL = "https://codeload.github.com/arancormonk/pffft-neo/tar.gz/e8596da7ce2b28b325b3224bf95bcf88427aefbb"
PFFFT_SHA256 = "db95437f1deb7022cc5c551a35743e94635c6bf9e1124c6ab710a7ba727a7c09"
URL = re.compile(
    r"https://(?:codeload\.github\.com/[\w.-]+/[\w.-]+/legacy\.tar\.gz|snapshot\.debian\.org/file)/[a-f0-9]{40}",
    re.ASCII,
)


def require_pffft(archives: dict, programs: set[str]) -> None:
    """Check the separate source dependency before planning or fetching either relink."""
    required = programs & {"dsd-fme-neo", "dsd-pool"}
    pin = archives.get("pffft-neo.tgz", {})
    if required and (
        pin.get("sha256") != PFFFT_SHA256 or not required.issubset(pin.get("components", []))
    ):
        raise ValueError("missing or wrong pffft-neo.tgz pin")


def archive_url(filename: str, url: str) -> str:
    """Allow only exact exceptions to the legacy and snapshot archive formats."""
    if filename == "pffft-neo.tgz":
        if url != PFFFT_URL:
            raise ValueError("invalid pffft-neo.tgz URL")
        return url
    if filename == ROBOTO and url == ROBOTO_URL:
        return url
    if not re.fullmatch(
        r"[A-Za-z0-9][A-Za-z0-9.+_-]*\.(?:tgz|dsc|tar\.xz)", filename
    ) or not URL.fullmatch(url):
        raise ValueError("invalid source pin")
    return url


def unique(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("duplicate JSON field")
    return fields


def plan(data: dict, selected: list[str]) -> dict:
    components = {}
    for name, packages in data["ubuntu"].items():
        if (
            not isinstance(packages, list)
            or not packages
            or not all(
                re.fullmatch(r"[a-z0-9][a-z0-9.+-]*=[0-9][a-zA-Z0-9.:+~-]*", p) for p in packages
            )
        ):
            raise ValueError("invalid Ubuntu source")
        components[name] = {"sources": {}, "ubuntu": packages}
    for filename, entry in data["archives"].items():
        names = entry["components"]
        archive_url(filename, entry["url"])
        if (
            not re.fullmatch(r"[a-f0-9]{64}", entry["sha256"])
            or not isinstance(names, list)
            or not names
        ):
            raise ValueError("invalid source pin")
        for name in names:
            component = components.setdefault(name, {"sources": {}, "ubuntu": []})
            component["sources"][filename] = entry["sha256"]
    if (
        not components
        or set(selected) - components.keys()
        or not all(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", name) for name in components)
    ):
        raise ValueError("empty plan or unknown component")
    require_pffft(data["archives"], set(components))
    return {name: components[name] for name in selected} if selected else components


def stage(output: Path, archives: dict, components: dict) -> None:
    if output.exists() or output.is_symlink():
        raise ValueError("output must not exist")
    wanted = {name for component in components.values() for name in component["sources"]}
    with tempfile.TemporaryDirectory(dir=output.parent) as tmp, httpx.Client(timeout=60) as client:
        folder = Path(tmp) / "inputs"
        folder.mkdir()
        for filename in sorted(wanted):
            entry = archives[filename]
            digest = hashlib.sha256()
            with (
                client.stream("GET", entry["url"]) as response,
                (folder / filename).open("xb") as f,
            ):
                response.raise_for_status()
                for block in response.iter_bytes():
                    if f.tell() + len(block) > 256 * 1024 * 1024:
                        raise ValueError(f"oversize source: {filename}")
                    digest.update(block)
                    f.write(block)
            if not (folder / filename).stat().st_size or digest.hexdigest() != entry["sha256"]:
                raise ValueError(f"wrong SHA256: {filename}")
        folder.rename(output)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--output", type=Path, help="download to a new directory (default: dry run)"
    )
    parser.add_argument("components", nargs="*", help="limit to named components (default: all)")
    args = parser.parse_args(argv)
    try:
        data = json.loads(LOCK.read_bytes(), object_pairs_hook=unique)
        components = plan(data, args.components)
        if args.output:
            stage(args.output, data["archives"], components)
    except ValueError as exc:
        print(exc, file=sys.stderr)
        return 1
    except AttributeError, KeyError, OSError, TypeError, httpx.HTTPError:
        print("invalid source lock or download failed", file=sys.stderr)
        return 1
    print(json.dumps(components, sort_keys=True, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
