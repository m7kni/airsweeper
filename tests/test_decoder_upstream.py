"""Offline checks for the maintainer's source staging command."""

import hashlib
import json

import httpx
import pytest

from tools import decoder_upstream


@pytest.fixture
def pins(tmp_path, monkeypatch):
    lock = tmp_path / "lock.json"
    monkeypatch.setattr(decoder_upstream, "LOCK", lock)
    lock.write_text(
        json.dumps(
            {
                "archives": {
                    "example.tgz": {
                        "components": ["first", "second"],
                        "url": "https://codeload.github.com/example/demo/legacy.tar.gz/" + "a" * 40,
                        "sha256": hashlib.sha256(b"source").hexdigest(),
                    },
                    "example.debian.tar.xz": {
                        "components": ["second"],
                        "url": "https://snapshot.debian.org/file/" + "b" * 40,
                        "sha256": hashlib.sha256(b"patches").hexdigest(),
                    },
                },
                "ubuntu": {"second": ["library=1:2.0~rc+dfsg-3"]},
            }
        )
    )
    return lock


def test_offline_mapping(pins, capsys, monkeypatch):
    def offline(*args, **kwargs):
        pytest.fail("unexpected download")

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", offline)
    assert decoder_upstream.main(["second"]) == 0
    assert json.loads(capsys.readouterr().out) == {
        "second": {
            "sources": {
                "example.tgz": hashlib.sha256(b"source").hexdigest(),
                "example.debian.tar.xz": hashlib.sha256(b"patches").hexdigest(),
            },
            "ubuntu": ["library=1:2.0~rc+dfsg-3"],
        }
    }
    assert decoder_upstream.main(["unknown"]) == 1


def test_download_all_or_nothing(pins, monkeypatch, tmp_path):
    source = b"changed"

    def serve(self, request):
        if request.url.host == "snapshot.debian.org":
            return httpx.Response(200, content=b"patches")
        return httpx.Response(200, content=source)

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", serve)
    output = tmp_path / "stage"
    args = ["--output", str(output)]
    assert decoder_upstream.main(args) == 1
    assert not output.exists()
    source = b"source"
    assert decoder_upstream.main(args) == 0
    assert {f.name: f.read_bytes() for f in output.iterdir()} == {
        "example.tgz": b"source",
        "example.debian.tar.xz": b"patches",
    }
    assert decoder_upstream.main(args) == 1


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("https://", "http://"),
        ("example.tgz", "../example.tgz"),
        ("a" * 40, "main"),
        ('"archives":', '"archives": {}, "archives":'),
    ],
)
def test_reject_invalid_pins(pins, old, new):
    pins.write_text(pins.read_text().replace(old, new))
    assert decoder_upstream.main([]) == 1
