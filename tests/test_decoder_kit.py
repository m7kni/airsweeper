"""Invented, non-runnable Linux files through decoder-programs. No vendor API."""

import json
import os
import platform
import struct
import subprocess
import sys

import pytest

from airsweeper import cli


def _elf(machine, *, service=False):
    header = bytearray(64)
    header[:7] = b"\x7fELF\x02\x01\x01"
    struct.pack_into("<HHIQQ", header, 16, 2 if service else 3, machine, 1, int(service), 64)
    struct.pack_into("<HHH", header, 52, 64, 56, 1)
    return bytes(header) + struct.pack("<II48x", 1, 5)


def _kit(source, machine):
    for folder in ("bin", "lib", "include"):
        (source / folder).mkdir(parents=True)
    (source / "include/sdrplay_api.h").write_text('#include "support.h"\n')
    (source / "include/support.h").write_text("// invented\n")
    service = source / "bin/sdrplay_apiService"
    service.write_bytes(_elf(machine, service=True))
    service.chmod(0o755)
    (source / "lib/libsdrplay_api.so.9.1").write_bytes(_elf(machine))
    (source / "lib/libsdrplay_api.so.9").symlink_to("libsdrplay_api.so.9.1")
    (source / "lib/libsdrplay_api.so").symlink_to("libsdrplay_api.so.9")


@pytest.fixture
def paths(tmp_path, monkeypatch):
    source = tmp_path / "kit"
    root = tmp_path / "decoders"
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setenv("AIRSWEEPER_DECODER_DIR", str(root))
    monkeypatch.delenv("AIRSWEEPER_SDRPLAY_ACCEPT_LICENSE", raising=False)
    return source, root


def _list(capsys):
    capsys.readouterr()
    assert cli.main(["decoder-programs", "list", "--json"]) == 0
    rows = json.loads(capsys.readouterr().out)["programs"]
    return next(row for row in rows if row["program"] == "sdrplay")


@pytest.mark.parametrize("cpu, machine", [("x86_64", 62), ("aarch64", 183)])
def test_local_kit_and_inventory(paths, monkeypatch, capsys, cpu, machine):
    source, root = paths
    monkeypatch.setattr(platform, "machine", lambda: cpu)
    _kit(source, machine)
    assert _list(capsys)["extra_state"] == "missing"
    args = ["decoder-programs", "fetch", "sdrplay", "--kit", str(source), "--accept-terms"]
    assert cli.main(args) == 0
    installed = root / "sdrplay"
    assert os.access(installed / "bin/sdrplay_apiService", os.X_OK)
    for name in ("libsdrplay_api.so", "libsdrplay_api.so.9", "libsdrplay_api.so.9.1"):
        library = installed / "lib" / name
        assert library.read_bytes() == _elf(machine) and not library.is_symlink()
    assert (source / "lib/libsdrplay_api.so").is_symlink()
    assert (installed / "include/support.h").read_text() == "// invented\n"
    assert "AIRSWEEPER_SDRPLAY_ACCEPT_LICENSE" not in os.environ
    row = _list(capsys)
    assert row["extra_state"] == "installed" and row["availability"] == "present"
    assert row["version"] is None and "AIRSWEEPER_SDRPLAY_ACCEPT_LICENSE=1" in row["action"]
    service = installed / "bin/sdrplay_apiService"
    service.write_bytes(_elf(183 if machine == 62 else 62, service=True))
    assert _list(capsys)["extra_state"] == "wrong_processor"
    service.write_bytes(b"bad")
    assert _list(capsys)["extra_state"] == "invalid"
    assert cli.main(args) == 1 and service.read_bytes() == b"bad"


@pytest.mark.parametrize(
    "problem", ["outside", "header", "directory", "loop", "wrong_library", "empty_dest"]
)
def test_unsafe_or_incompatible_copy_refused(paths, monkeypatch, capsys, problem):
    source, root = paths
    monkeypatch.setattr(platform, "machine", lambda: "x86_64")
    _kit(source, 62)
    outside = root.parent / "outside"
    outside.write_bytes(_elf(62))
    link = source / "lib/libsdrplay_api.so"
    if problem == "directory":
        (source / "lib").rename(root.parent / "other")
        (source / "lib").symlink_to(root.parent / "other")
    elif problem == "header":
        (source / "include/extra.h").symlink_to(outside)
    elif problem == "wrong_library":
        (source / "lib/libsdrplay_api.so.9.1").write_bytes(_elf(183))
    elif problem == "empty_dest":
        (root / "sdrplay").mkdir(parents=True)
    else:
        link.unlink()
        link.symlink_to("../../outside" if problem == "outside" else link.name)
    assert (
        cli.main(["decoder-programs", "fetch", "sdrplay", "--kit", str(source), "--accept-terms"])
        == 1
    )
    if problem == "wrong_library":
        assert "wrong_processor" in capsys.readouterr().err
    if problem == "empty_dest":
        assert not list((root / "sdrplay").iterdir())
    else:
        assert not root.exists() or not list(root.iterdir())
    assert outside.read_bytes() == _elf(62)


def test_failed_publication_removes_only_new_kit(paths, monkeypatch):
    source, root = paths
    monkeypatch.setattr(platform, "machine", lambda: "x86_64")
    _kit(source, 62)
    root.mkdir()
    keep = root / "other"
    keep.write_text("unchanged")
    rename = os.rename

    def interrupt(src, dst):
        if dst == root / "sdrplay/bin":
            raise OSError("interrupted")
        return rename(src, dst)

    monkeypatch.setattr(os, "rename", interrupt)
    assert (
        cli.main(["decoder-programs", "fetch", "sdrplay", "--kit", str(source), "--accept-terms"])
        == 1
    )
    assert list(root.iterdir()) == [keep] and keep.read_text() == "unchanged"


def test_explicit_consent_and_local_source_required(paths):
    source, root = paths
    _kit(source, 183 if platform.machine() in ("aarch64", "arm64") else 62)

    def run(*args, answer="yes\n"):
        return subprocess.run(
            [sys.executable, "-m", "airsweeper", "decoder-programs", "fetch", *args],
            env={
                "HOME": str(root.parent),
                "PATH": str(root.parent),
                "AIRSWEEPER_DECODER_DIR": str(root),
            },
            text=True,
            input=answer,
            capture_output=True,
            timeout=15,
            check=False,
        )

    assert run("sdrplay", "--accept-terms").returncode == 2
    assert run("all", "--kit", str(source)).returncode == 2
    args = ("sdrplay", "--kit", str(source))
    result = run(*args, answer="no\n")
    assert result.returncode == 1 and "SDRplay proprietary" in result.stdout
    assert not root.exists()
    result = run(*args)
    assert result.returncode == 0, result.stderr
    assert (root / "sdrplay/lib/libsdrplay_api.so").is_file()
