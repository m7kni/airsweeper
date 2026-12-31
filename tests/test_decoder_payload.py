"""Run the pre-import payload check against disposable, invented image trees."""

import json
import os
import subprocess
import sys
from hashlib import sha256
from pathlib import Path

import pytest

TOOL = Path(__file__).resolve().parents[1] / "tools/decoder_payload.py"
POOL = "voice/dsd-pool"
PACKAGE = "tools/js8env/{lib}/python3.14/site-packages/js8py"
# In path-string order, which differs from sorting by path components.
SOURCES = ("__init__.py", "a.py", "b.py", "c.py", "part.py", "part/nested.py", "z.py")


def _put(path: Path, content: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)


def _program(path: str, arch: str) -> bytes:
    return f"invented {path} for {arch}\n".encode()


def _tree(image: Path, arch: str) -> tuple[Path, Path]:
    root = image / "opt/decoders/root"
    programs = {}
    for name, path in (("dsd-pool", POOL), ("invented", "usr/bin/example")):
        _put(root / path, _program(path, arch))
        programs[name] = {
            "result": "included" if name == "dsd-pool" else "candidate",
            "path": path,
            "sha256_amd64": sha256(_program(path, "amd64")).hexdigest(),
            "sha256_arm64": sha256(_program(path, "arm64")).hexdigest(),
        }

    # Valid as source but must never execute, and the pickle bytes are deliberately invalid.
    sources = {name: f"raise RuntimeError({name!r})\n".encode() for name in SOURCES}
    pickle_bytes = b"invented data, not a pickle\n"
    for lib in ("lib64", "lib"):
        package = root / PACKAGE.format(lib=lib)
        for name in reversed(SOURCES):
            _put(package / name, sources[name])
        _put(package / "jsc_map.pickle", pickle_bytes)
    lines = "".join(f"{sha256(sources[name]).hexdigest()}  {name}\n" for name in SOURCES)
    js8_digest = sha256(lines.encode()).hexdigest()
    programs["js8py"] = {
        "result": "included",
        "path": "tools/js8env",
        "sha256_amd64": js8_digest,
        "sha256_arm64": js8_digest,
        "sha256_jsc_map_pickle": sha256(pickle_bytes).hexdigest(),
    }
    for name in ("ardopcf", "dsd-neo"):
        programs[name] = {"result": "left out", "path": None}
    manifest = image / "manifest.json"
    manifest.write_text(
        json.dumps({"programs": programs, "format": 1, "layout": "/opt/decoders"}),
        encoding="utf-8",
    )
    return root, manifest


def _check(image: Path, manifest: Path, arch: str = "amd64") -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            sys.executable,
            "-IS",
            str(TOOL),
            "--manifest",
            str(manifest),
            "--image-root",
            str(image),
            "--arch",
            arch,
        ],
        check=False,
        capture_output=True,
        text=True,
        timeout=10,
    )


def _reject(result: subprocess.CompletedProcess[str], *diagnostics: str) -> None:
    assert result.returncode == 1, result.stdout + result.stderr
    for diagnostic in diagnostics:
        assert diagnostic in result.stderr


@pytest.mark.parametrize("arch", ["amd64", "arm64"])
def test_checks_target_architecture_without_importing_payload(tmp_path, arch):
    _, manifest = _tree(tmp_path, arch)
    checked = _check(tmp_path, manifest, arch)
    assert checked.returncode == 0, checked.stderr
    assert f"3 selected decoder programs for {arch}" in checked.stdout
    other = "amd64" if arch == "arm64" else "arm64"
    _reject(_check(tmp_path, manifest, other), "SHA256 mismatch", POOL)


@pytest.mark.parametrize("replacement", ["missing", "wrong", "symlink", "fifo"])
def test_selected_pool_requires_matching_regular_file(tmp_path, replacement):
    root, manifest = _tree(tmp_path, "amd64")
    pool = root / POOL
    pool.unlink()
    if replacement == "wrong":
        pool.write_bytes(b"stale pool")
    elif replacement == "symlink":
        outside = tmp_path / "matching-content"
        outside.write_bytes(_program(POOL, "amd64"))
        pool.symlink_to(outside)
    elif replacement == "fifo":
        os.mkfifo(pool)
    reason = {"missing": "missing", "wrong": "SHA256 mismatch"}.get(
        replacement, "not a regular file"
    )
    _reject(_check(tmp_path, manifest), reason, POOL)


def test_also_checks_candidate_programs_after_the_pool(tmp_path):
    root, manifest = _tree(tmp_path, "amd64")
    (root / "usr/bin/example").unlink()
    _reject(_check(tmp_path, manifest), "missing", "usr/bin/example")


@pytest.mark.parametrize("lib", ["lib", "lib64"])
@pytest.mark.parametrize("fault", ["changed source", "extra source", "missing source", "pickle"])
def test_both_js8py_copies_are_checked(tmp_path, lib, fault):
    root, manifest = _tree(tmp_path, "amd64")
    relative = PACKAGE.format(lib=lib)
    package = root / relative
    if fault == "changed source":
        _put(package / "a.py", b"# modified\n")
    elif fault == "extra source":
        _put(package / "extra.py", b"# extra\n")
    elif fault == "missing source":
        (package / "a.py").unlink()
    else:
        _put(package / "jsc_map.pickle", b"changed map\n")
    reason = (
        "exactly 7 .py files" if fault in ("extra source", "missing source") else "SHA256 mismatch"
    )
    path = f"{relative}/jsc_map.pickle" if fault == "pickle" else relative
    _reject(_check(tmp_path, manifest), reason, path)


def test_rejects_js8py_layout_aliased_to_other_copy(tmp_path):
    root, manifest = _tree(tmp_path, "amd64")
    venv = root / "tools/js8env"
    (venv / "lib64").rename(venv / "unused")
    (venv / "lib64").symlink_to("lib", target_is_directory=True)
    _reject(_check(tmp_path, manifest), "not a real directory", "tools/js8env/lib64")


@pytest.mark.parametrize(
    ("entry", "target"),
    [
        ("ardopcf", None),
        ("alias", "../bin/ardopcf"),
        ("dsd-neo", None),
        ("alias", "/usr/bin/dsd-neo"),
        ("libmbe-neo.so.2", "missing-target"),
        ("alias.so", "libmbe-neo.so.2.1"),
    ],
)
def test_rejects_excluded_entries_not_in_selection(tmp_path, entry, target):
    root, manifest = _tree(tmp_path, "amd64")
    found = root / "usr/bin" / entry
    if target is None:
        found.write_bytes(b"invented excluded payload")
    else:
        found.symlink_to(target)
    _reject(_check(tmp_path, manifest), "excluded decoder entry", entry)


@pytest.mark.parametrize("name", ["ardopcf", "dsd-neo"])
def test_rejects_excluded_program_selected_under_another_path(tmp_path, name):
    _, manifest = _tree(tmp_path, "amd64")
    data = json.loads(manifest.read_bytes())
    data["programs"][name] = data["programs"].pop("invented")
    manifest.write_text(json.dumps(data))
    _reject(_check(tmp_path, manifest), "excluded decoder selected", name)


@pytest.mark.parametrize(
    ("change", "diagnostic"),
    [
        ("escape", "invalid relative manifest path"),
        ("absolute", "invalid relative manifest path"),
        ("arch digest missing", "requires a valid sha256_amd64"),
        ("duplicate key", "duplicate manifest key"),
        ("selection empty", "selects no decoder programs"),
    ],
)
def test_rejects_invalid_manifest(tmp_path, change, diagnostic):
    _, manifest = _tree(tmp_path, "amd64")
    data = json.loads(manifest.read_text(encoding="utf-8"))
    if change == "escape":
        data["programs"]["dsd-pool"]["path"] = "../matching-content"
    elif change == "absolute":
        data["programs"]["dsd-pool"]["path"] = f"/{POOL}"
    elif change == "arch digest missing":
        del data["programs"]["dsd-pool"]["sha256_amd64"]
    elif change == "selection empty":
        data["programs"] = {"invented": {"result": "left out"}}
    text = json.dumps(data)
    if change == "duplicate key":
        text = text[:-1] + ', "programs": {}}'
    manifest.write_text(text, encoding="utf-8")
    _reject(_check(tmp_path, manifest), diagnostic)
