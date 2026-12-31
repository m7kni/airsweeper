"""Invented, non-runnable Linux files and a synthetic Makeself archive. No vendor API."""

import hashlib
import io
import json
import os
import platform
import struct
import subprocess
import sys
import tarfile
from dataclasses import replace

import pytest

from airsweeper import cli, decoder_install, decoder_kit
from airsweeper.decoder_programs import PROGRAMS, Download

_FETCH = ["decoder-programs", "fetch", "sdrplay"]
_URL = "https://www.sdrplay.com/software/invented.run"
_PREFIX = b"#!/bin/sh\nexit 99\n".ljust(12758, b" ")


def _elf(machine, *, service=False):
    header = bytearray(64)
    header[:7] = b"\x7fELF\x02\x01\x01"
    struct.pack_into("<HHIQQ", header, 16, 2 if service else 3, machine, 1, int(service), 64)
    struct.pack_into("<HHH", header, 52, 64, 56, 1)
    return bytes(header) + struct.pack("<II48x", 1, 5)


def _archive(monkeypatch, problem=""):
    payload = {
        "inc/sdrplay_api.h": b"// invented",
        **{f"inc/support{i}.h": b"// invented" for i in range(9)},
        "sdrplay_license.txt": b"invented licence",
        "amd64/sdrplay_apiService": _elf(62, service=True),
        "amd64/libsdrplay_api.so.3.15": _elf(183 if problem == "wrong_library" else 62),
        "arm64/sdrplay_apiService": _elf(183, service=True),
        "arm64/libsdrplay_api.so.3.15": _elf(183),
        "inc/../../escape.h": b"not a header",
        "setup.sh": b"not selected",
    }
    pins = {name: hashlib.sha256(data).hexdigest() for name, data in payload.items()}
    if problem == "missing":
        del payload["inc/support8.h"]
    if problem == "digest":
        payload["sdrplay_license.txt"] = b"changed"
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w:gz") as archive:
        for name, data in payload.items():
            member = tarfile.TarInfo("./" + name)
            if problem in ("link", "hardlink") and name == "inc/support2.h":
                member.type = tarfile.SYMTYPE if problem == "link" else tarfile.LNKTYPE
                member.linkname = "../../outside"
            else:
                member.size = len(data)
            archive.addfile(member, io.BytesIO(data))
            if problem == "duplicate" and name == "inc/support3.h":
                archive.addfile(member, io.BytesIO(data))
    data = _PREFIX + out.getvalue()
    monkeypatch.setattr(decoder_kit, "SIZE", len(data))
    monkeypatch.setattr(decoder_kit, "SHA256", pins)
    asset = Download(platform.machine(), _URL, hashlib.sha256(data).hexdigest())
    monkeypatch.setitem(PROGRAMS, "sdrplay", replace(PROGRAMS["sdrplay"], downloads=(asset,)))
    return data


@pytest.fixture
def paths(tmp_path, monkeypatch):
    source = tmp_path / "vendor.run"
    root = tmp_path / "decoders"
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setenv("AIRSWEEPER_DECODER_DIR", str(root))
    monkeypatch.delenv("AIRSWEEPER_SDRPLAY_ACCEPT_LICENSE", raising=False)
    monkeypatch.setattr(platform, "system", lambda: "Linux")
    monkeypatch.setattr(platform, "machine", lambda: "x86_64")
    monkeypatch.setattr(decoder_install, "HTTPSConnection", lambda *a, **kw: pytest.fail("network"))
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
    data = _archive(monkeypatch)
    source.write_bytes(data)
    source.chmod(0o444)
    assert _list(capsys)["extra_state"] == "missing"
    args = [*_FETCH, "--input", str(source), "--accept-terms"]
    assert cli.main(args) == 0
    installed = root / "sdrplay"
    assert os.access(installed / "bin/sdrplay_apiService", os.X_OK)
    for name in ("libsdrplay_api.so", "libsdrplay_api.so.3"):
        library = installed / "lib" / name
        assert library.read_bytes() == _elf(machine) and not library.readlink().is_absolute()
    assert source.read_bytes() == data
    assert (installed / "include/support8.h").read_bytes() == b"// invented"
    assert (installed / "sdrplay_license.txt").read_bytes() == b"invented licence"
    assert not (installed / "setup.sh").exists() and not (root / "escape.h").exists()
    assert "AIRSWEEPER_SDRPLAY_ACCEPT_LICENSE" not in os.environ
    row = _list(capsys)
    assert row["extra_state"] == "installed" and row["availability"] == "present"
    assert row["version"] == "3.15.2" and "AIRSWEEPER_SDRPLAY_ACCEPT_LICENSE=1" in row["action"]
    service = installed / "bin/sdrplay_apiService"
    service.write_bytes(_elf(183 if machine == 62 else 62, service=True))
    assert _list(capsys)["extra_state"] == "wrong_processor"
    service.write_bytes(b"bad")
    assert _list(capsys)["extra_state"] == "invalid"
    assert cli.main(args) == 1 and service.read_bytes() == b"bad"


def test_repeat_fetch_preserves_verified_kit(paths, monkeypatch):
    source, root = paths
    source.write_bytes(_archive(monkeypatch))
    args = [*_FETCH, "--input", str(source), "--accept-terms"]
    assert cli.main(args) == 0

    def snapshot():
        tree = {}
        for path in root.rglob("*"):
            info = path.lstat()
            content = (
                path.readlink()
                if path.is_symlink()
                else None
                if path.is_dir()
                else path.read_bytes()
            )
            tree[path] = (info.st_ino, info.st_mode, info.st_mtime_ns, content)
        return tree

    installed = snapshot()
    source.unlink()
    assert cli.main(args) == 0, "repeat fetch rejected a verified SDRplay kit"
    assert cli.main(_FETCH) == 0
    assert snapshot() == installed

    service = root / "sdrplay/bin/sdrplay_apiService"
    for incompatible in (_elf(183, service=True), _elf(62, service=True) + b"changed"):
        service.write_bytes(incompatible)
        damaged = snapshot()
        assert cli.main(_FETCH) == 1
        assert snapshot() == damaged


@pytest.mark.parametrize("problem", ["outside", "header", "directory", "loop"])
def test_installed_kit_rejects_unsafe_links(paths, monkeypatch, capsys, problem):
    source, root = paths
    source.write_bytes(_archive(monkeypatch))
    assert cli.main([*_FETCH, "--input", str(source), "--accept-terms"]) == 0
    kit = root / "sdrplay"
    outside = root.parent / "outside"
    outside.write_bytes(_elf(62))
    link = kit / "lib/libsdrplay_api.so"
    if problem == "directory":
        (kit / "lib").rename(root.parent / "other")
        (kit / "lib").symlink_to(root.parent / "other")
    elif problem == "header":
        (kit / "include/extra.h").symlink_to(outside)
    else:
        link.unlink()
        link.symlink_to("../../../outside" if problem == "outside" else link.name)
    assert _list(capsys)["extra_state"] == "invalid"
    assert outside.read_bytes() == _elf(62)


@pytest.mark.parametrize(
    "problem",
    [
        "missing",
        "link",
        "hardlink",
        "digest",
        "duplicate",
        "wrong_library",
        "empty_dest",
        "checksum",
        "size",
    ],
)
def test_unsafe_or_incompatible_copy_refused(paths, monkeypatch, capsys, problem):
    source, root = paths
    data = _archive(monkeypatch, problem)
    if problem == "empty_dest":
        (root / "sdrplay").mkdir(parents=True)
    if problem == "checksum":
        data = b"X" + data[1:]
    if problem == "size":
        monkeypatch.setattr(decoder_kit, "SIZE", len(data) + 1)
    source.write_bytes(data)
    assert cli.main([*_FETCH, "--input", str(source), "--accept-terms"]) == 1
    error = capsys.readouterr().err
    if problem == "wrong_library":
        assert "wrong_processor" in error
    if problem == "checksum":
        assert "checksum mismatch" in error
    if problem == "empty_dest":
        assert not list((root / "sdrplay").iterdir())
    else:
        assert not root.exists() or not list(root.iterdir())


def test_failed_publication_removes_only_new_kit(paths, monkeypatch):
    source, root = paths
    source.write_bytes(_archive(monkeypatch))
    root.mkdir()
    keep = root / "other"
    keep.write_text("unchanged")
    rename = os.rename

    def interrupt(src, dst):
        if dst == root / "sdrplay/bin":
            raise OSError("interrupted")
        return rename(src, dst)

    monkeypatch.setattr(os, "rename", interrupt)
    assert cli.main([*_FETCH, "--input", str(source), "--accept-terms"]) == 1
    assert list(root.iterdir()) == [keep] and keep.read_text() == "unchanged"


def test_direct_vendor_fetch_requires_separate_agreement(paths, monkeypatch, capsys):
    _, root = paths
    data = _archive(monkeypatch)
    monkeypatch.setattr("sys.stdin", io.StringIO("no\n"))
    assert cli.main(_FETCH) == 1 and not root.exists()
    result = capsys.readouterr()
    assert "Nothing installed" in result.err
    prompt = result.out
    assert "sdrplay_license.txt" in prompt and "https://sdrplay.com/hardware-api/" in prompt

    class Connection(io.BytesIO):
        status = 200

        def __init__(self, host, timeout):
            assert host == "www.sdrplay.com" and timeout > 0
            super().__init__(data)

        def request(self, method, path, headers):
            assert method == "GET" and path == "/software/invented.run"
            assert "Authorization" not in headers

        def getresponse(self):
            return self

    monkeypatch.setattr(decoder_install, "HTTPSConnection", Connection)
    monkeypatch.setattr("sys.stdin", io.StringIO("yes\n"))
    assert cli.main(_FETCH) == 0
    assert (root / "sdrplay/lib/libsdrplay_api.so").read_bytes() == _elf(62)


def test_all_excludes_hardware_agreement(paths, monkeypatch, capsys):
    _, root = paths
    _archive(monkeypatch)
    monkeypatch.delitem(PROGRAMS, "ardopcf")
    assert cli.main(["decoder-programs", "fetch", "all", "--accept-terms"]) == 0
    assert "SDRplay" not in capsys.readouterr().out and not root.exists()


def test_cli_refuses_unverified_input(paths):
    source, root = paths
    source.write_bytes(b"invented unverified file")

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

    assert run("sdrplay", "--kit", str(root)).returncode == 2
    assert run("all", "--input", str(source)).returncode == 2
    args = ("sdrplay", "--input", str(source))
    result = run(*args, answer="no\n")
    assert result.returncode == 1 and "SDRplay API licence" in result.stdout
    assert "Nothing installed" in result.stderr
    result = run(*args)
    assert result.returncode == 1 and "checksum mismatch" in result.stderr
    assert not root.exists()
