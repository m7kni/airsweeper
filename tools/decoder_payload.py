"""Check the selected decoder files before importing anything from the payload."""

import argparse
import json
import re
import stat
from hashlib import file_digest, sha256
from pathlib import Path

LAYOUT = Path("/opt/decoders")
JS8_VENV = Path("tools/js8env")


def _unique_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate manifest key: {key!r}")
        result[key] = value
    return result


def _manifest_path(value: object) -> Path:
    if (
        not isinstance(value, str)
        or any(part in ("", ".", "..") for part in value.split("/"))
        or any(char in value for char in "\\\0\r\n")
    ):
        raise ValueError(f"invalid relative manifest path: {value!r}")
    return Path(value)


def _require_path(root: Path, relative: Path, *, directory: bool = False) -> Path:
    """Require a real entry and real parent directories in the assembled image."""
    current = root
    for depth, name in enumerate(relative.parts, start=1):
        current /= name
        want_dir = directory or depth < len(relative.parts)
        label = current.relative_to(root).as_posix()
        try:
            mode = current.lstat().st_mode
        except FileNotFoundError as exc:
            raise ValueError(f"missing {label!r}") from exc
        if want_dir and not stat.S_ISDIR(mode):
            raise ValueError(f"not a real directory: {label!r}")
        if not want_dir and not stat.S_ISREG(mode):
            raise ValueError(f"not a regular file: {label!r}")
    return current


def _denied(name: str) -> bool:
    return name in ("ardopcf", "dsd-neo", "libmbe-neo.so.2") or name.startswith("libmbe-neo.so.2.")


def _walk_error(exc: OSError) -> None:
    raise exc


def _reject_denied_entries(payload: Path) -> None:
    for base, dirs, files in payload.walk(on_error=_walk_error):
        for name in dirs + files:
            entry = base / name
            if _denied(name) or (
                entry.is_symlink() and any(_denied(part) for part in entry.readlink().parts)
            ):
                raise ValueError(
                    f"excluded decoder entry: {entry.relative_to(payload).as_posix()!r}"
                )


def _digest(path: Path) -> str:
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def _expected_digest(record: dict[str, object], key: str, name: str) -> str:
    value = record.get(key)
    if not isinstance(value, str) or not re.fullmatch("[0-9a-f]{64}", value):
        raise ValueError(f"{name!r} requires a valid {key}")
    return value


def _compare(actual: str, expected: str, label: str) -> None:
    if actual != expected:
        raise ValueError(f"SHA256 mismatch: {label!r}")


def _verify_js8py(root: Path, path: Path, expected: str, pickle_digest: str) -> None:
    if path != JS8_VENV:
        raise ValueError(f"js8py must use {JS8_VENV.as_posix()!r}")
    for lib in ("lib", "lib64"):
        relative = path / lib / "python3.14/site-packages/js8py"
        package = _require_path(root, relative, directory=True)
        sources = []
        for base, dirs, files in package.walk(on_error=_walk_error):
            for name in dirs + files:
                entry = base / name
                if entry.is_symlink():
                    raise ValueError(f"symlink in JS8Py: {entry.relative_to(root).as_posix()!r}")
                if name.endswith(".py"):
                    sources.append(entry.relative_to(package).as_posix())
        if len(sources) != 7:
            raise ValueError(f"expected exactly 7 .py files in {relative.as_posix()!r}")
        lines = "".join(
            f"{_digest(_require_path(package, _manifest_path(name)))}  {name}\n"
            for name in sorted(sources)
        )
        _compare(sha256(lines.encode()).hexdigest(), expected, relative.as_posix())
        pickle_path = relative / "jsc_map.pickle"
        _compare(_digest(_require_path(root, pickle_path)), pickle_digest, pickle_path.as_posix())


def _verify(manifest: Path, image_root: Path, arch: str) -> int:
    data = json.loads(manifest.read_text(encoding="utf-8"), object_pairs_hook=_unique_keys)
    if not isinstance(data, dict) or type(data.get("format")) is not int or data["format"] != 1:
        raise ValueError("expected a format 1 decoder manifest")
    if data.get("layout") != LAYOUT.as_posix() or not isinstance(data.get("programs"), dict):
        raise ValueError("expected the /opt/decoders layout and a programs object")

    payload = _require_path(image_root, LAYOUT.relative_to("/"), directory=True)
    root = _require_path(payload, Path("root"), directory=True)
    _reject_denied_entries(payload)
    count = 0
    for name, record in data["programs"].items():
        if not isinstance(record, dict):
            raise TypeError(f"invalid program entry: {name!r}")
        result = record.get("result")
        if result == "left out":
            continue
        if result not in ("candidate", "included"):
            raise ValueError(f"unknown selection result for {name!r}")
        if _denied(name):
            raise ValueError(f"excluded decoder selected: {name!r}")
        path = _manifest_path(record.get("path"))
        expected = _expected_digest(record, f"sha256_{arch}", name)
        if name == "js8py":
            _verify_js8py(
                root, path, expected, _expected_digest(record, "sha256_jsc_map_pickle", name)
            )
        else:
            _compare(_digest(_require_path(root, path)), expected, path.as_posix())
        count += 1
    if not count:
        raise ValueError("manifest selects no decoder programs")
    return count


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__,
        epilog="Checks candidate and included entries. A byte match does not imply release approval.",
    )
    parser.add_argument("--manifest", type=Path, required=True, help="format 1 JSON manifest")
    parser.add_argument(
        "--image-root", type=Path, required=True, help="assembled image filesystem root"
    )
    parser.add_argument(
        "--arch", choices=("amd64", "arm64"), required=True, help="target architecture"
    )
    args = parser.parse_args()
    try:
        count = _verify(args.manifest, args.image_root, args.arch)
    except (OSError, TypeError, ValueError) as exc:
        parser.exit(1, f"decoder payload: {exc}\n")
    print(f"Verified {count} selected decoder programs for {args.arch}")


if __name__ == "__main__":
    main()
