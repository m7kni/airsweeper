"""Offline publisher and invented executable through the decoder-programs CLI."""

import hashlib
import io
import json
import platform

import pytest

from airsweeper import cli, decoder_install
from airsweeper.decoder_programs import PROGRAMS, Download, Program
from airsweeper.listen.decoder import capture

_BODY = b"#!/bin/sh\nprintf invented"
_URL = "https://github.com/invented/example/releases/download/9.1/tool"
_CDN = "https://release-assets.githubusercontent.com/file?token=invented"
_FETCH = ["decoder-programs", "fetch", "ardopcf"]


@pytest.fixture
def folder(tmp_path, monkeypatch):
    root = tmp_path / "decoders"
    monkeypatch.setenv("AIRSWEEPER_DECODER_DIR", str(root))
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setattr(platform, "system", lambda: "Linux")
    monkeypatch.setattr(platform, "machine", lambda: "x86_64")
    monkeypatch.setattr(decoder_install, "HTTPSConnection", lambda *a, **kw: pytest.fail("network"))
    return root


def _publisher(monkeypatch, *, expected=_BODY, body=_BODY, redirect=_CDN):
    asset = Download("x86_64", _URL, hashlib.sha256(expected).hexdigest())
    monkeypatch.setitem(
        PROGRAMS,
        "ardopcf",
        Program(
            "ardopcf",
            ("listen-ardop",),
            licence="example terms",
            reason="manual consent",
            expected_version="9.1",
            downloads=(asset,),
            terms="example",
        ),
    )

    class Connection(io.BytesIO):
        def __init__(self, host, timeout):
            assert host in ("github.com", "release-assets.githubusercontent.com")
            assert timeout > 0
            self.status = 302 if host == "github.com" else 200
            super().__init__(body)

        def request(self, method, path, headers):
            assert "Authorization" not in headers
            assert method == "GET"
            assert path == (
                "/invented/example/releases/download/9.1/tool"
                if self.status == 302
                else "/file?token=invented"
            )

        def getresponse(self):
            if self.status == 200 and not body:
                raise TimeoutError("interrupted")
            return self

        def getheader(self, key):
            assert key == "Location"
            return redirect

    monkeypatch.setattr(decoder_install, "HTTPSConnection", Connection)


@pytest.mark.parametrize("answer", ["no\n", ""])
def test_no_consent_no_network_or_write(folder, monkeypatch, capsys, answer):
    monkeypatch.setattr("sys.stdin", io.StringIO(answer))
    assert cli.main(_FETCH) == 1
    output = capsys.readouterr()
    assert "MIT" in output.out and "Terms not accepted" in output.err
    assert not folder.exists()


def test_all_installs_once_and_reader_selects_verified_copy(folder, monkeypatch, capsys):
    _publisher(monkeypatch)
    monkeypatch.setattr("sys.stdin", io.StringIO("yes\n"))
    assert cli.main(["decoder-programs", "fetch", "all"]) == 0
    assert "dsd-neo" in capsys.readouterr().out
    assert capture(["ardopcf"], timeout=5).stdout == b"invented"
    assert cli.main(["decoder-programs", "list", "--json"]) == 0
    rows = json.loads(capsys.readouterr().out)["programs"]
    row = next(r for r in rows if r["program"] == "ardopcf")
    assert (row["source"], row["extra_version"]) == ("extra", "9.1")
    monkeypatch.setattr(decoder_install, "HTTPSConnection", lambda *a, **kw: pytest.fail("network"))
    assert cli.main([*_FETCH, "--accept-terms"]) == 0
    assert (folder / "ardopcf/bin/ardopcf").read_bytes() == _BODY


@pytest.mark.parametrize(
    "kwargs, message",
    [
        ({"body": b"incorrect"}, "checksum mismatch"),
        ({"body": b""}, "installation failed"),
        ({"redirect": "https://example.invalid/file?token=invented"}, "Unexpected publisher"),
        ({"expected": b"bad", "body": b"bad"}, "not_executable"),
        ({"expected": b"\x7fELF", "body": b"\x7fELF"}, "wrong_processor"),
        (
            {"expected": b"#!/missing/interpreter\n", "body": b"#!/missing/interpreter\n"},
            "missing_library",
        ),
    ],
)
def test_failed_install_leaves_other_files_alone(folder, monkeypatch, capsys, kwargs, message):
    _publisher(monkeypatch, **kwargs)
    folder.mkdir()
    keep = folder / "other"
    keep.write_bytes(_BODY)
    assert cli.main([*_FETCH, "--accept-terms"]) == 1
    error = capsys.readouterr().err
    assert message in error and "token=" not in error
    assert list(folder.iterdir()) == [keep] and keep.read_bytes() == _BODY


def test_manual_only_and_unknown_names_never_download(folder, capsys):
    assert cli.main(["decoder-programs", "fetch", "dsd-neo", "--accept-terms"]) == 1
    assert "extra-decoders.md" in capsys.readouterr().out
    assert cli.main(["decoder-programs", "fetch", "../other"]) == 2
    assert not folder.exists()
