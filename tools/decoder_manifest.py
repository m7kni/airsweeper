"""Export the decoder TOML inventory as format 1 JSON on stdout."""

import argparse
import json
import re
import tomllib
from pathlib import Path
from typing import Any

ARCHES = ("amd64", "arm64")
PACKAGE = r"[a-z0-9][a-z0-9.+-]*"
VERSION = r"[0-9][a-zA-Z0-9.:+~-]*"


def table(value: object, label: str, keys: set[str] | None = None) -> dict[str, Any]:
    if not isinstance(value, dict) or (keys is not None and value.keys() != keys):
        raise ValueError(f"invalid {label} table")
    return value


def field(value: object, pattern: str, label: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(pattern, value):
        raise ValueError(f"invalid {label}")
    return value


def programs(value: object) -> dict[str, dict[str, Any]]:
    records: dict[str, dict[str, Any]] = {}
    for name, raw in table(value, "programs").items():
        field(name, r"[a-zA-Z0-9][a-zA-Z0-9.+_~-]*", "program name")
        row = table(raw, name)
        if row == {"result": "left out"}:
            records[name] = {**row, "path": None}
            continue
        hashes = {f"sha256_{arch}" for arch in ARCHES}
        if name == "js8py":
            hashes.add("sha256_jsc_map_pickle")
        table(row, name, {"result", "path", "version", *hashes})
        field(row["result"], "candidate", f"{name} result")
        path = field(row["path"], r"[a-zA-Z0-9._+-]+(?:/[a-zA-Z0-9._+-]+)*", f"{name} path")
        if {".", ".."}.intersection(path.split("/")):
            raise ValueError(f"invalid {name} path")
        field(row["version"], r"[a-zA-Z0-9][a-zA-Z0-9 ._+~:()-]*", f"{name} version")
        for key in sorted(hashes):
            field(row[key], r"[0-9a-f]{64}", f"{name} {key}")
        records[name] = row
    if not any(row["result"] == "candidate" for row in records.values()):
        raise ValueError("no candidate programs")
    return records


def packages(value: object) -> dict[str, Any]:
    inventory = table(value, "packages", {"archive", *ARCHES})
    result: dict[str, Any] = {
        "archive": field(inventory["archive"], r"[!-~][ -~]*", "package archive")
    }
    for arch in ARCHES:
        rows = table(inventory[arch], f"{arch} packages")
        if not rows:
            raise ValueError(f"no {arch} packages")
        binaries = {}
        for name, raw in rows.items():
            field(name, PACKAGE, "binary package name")
            label = f"{arch}/{name}"
            row = table(raw, label, {"version", "source"})
            source = table(row["source"], f"{label} source", {"name", "version"})
            binaries[name] = {
                "version": field(row["version"], VERSION, f"{label} binary package version"),
                "source": field(source["name"], PACKAGE, f"{label} source package name"),
                "source_version": field(
                    source["version"], VERSION, f"{label} source package version"
                ),
            }
        result[arch] = binaries
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("inventory", type=Path)
    args = parser.parse_args()
    try:
        with args.inventory.open("rb") as source:
            data = table(
                tomllib.load(source), "inventory", {"format", "layout", "programs", "packages"}
            )
        if (
            type(data["format"]) is not int
            or data["format"] != 1
            or data["layout"] != "/opt/decoders"
        ):
            raise ValueError("expected format 1 and the /opt/decoders layout")
        data["programs"] = programs(data["programs"])
        data["packages"] = packages(data["packages"])
    except (OSError, ValueError) as exc:
        parser.exit(1, f"decoder manifest: {exc}\n")
    print(json.dumps(data, sort_keys=True, indent=2))


if __name__ == "__main__":
    main()
