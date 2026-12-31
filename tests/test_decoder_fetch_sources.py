"""Exercise the public source fetch command without network or package access."""

import hashlib
import io
import json
import tarfile

import httpx
import pytest

from tools import decoder_fetch_sources as fetch

ARCHIVE = "https://codeload.github.com/example/demo/legacy.tar.gz/" + "a" * 40
RAW = "https://raw.githubusercontent.com/example/demo/v1/example.cpp"
DEBIAN = "https://deb.debian.org/debian/pool/main/s/satdump/satdump_1.debian.tar.xz"


def sha(data):
    return hashlib.sha256(data).hexdigest()


@pytest.fixture
def inputs(tmp_path, monkeypatch):
    archive = io.BytesIO()
    with tarfile.open(fileobj=archive, mode="w:xz") as tar:
        item = tarfile.TarInfo("debian/copyright")
        item.size = 4
        tar.addfile(item, io.BytesIO(b"text"))
    downloads = {ARCHIVE: b"source", RAW: b'!abc" \n "def!', DEBIAN: archive.getvalue()}
    pins = {
        "demo.tgz": {"url": ARCHIVE, "components": ["demo"], "sha256": sha(b"source")},
        "unused.tgz": {"url": "not selected", "components": ["ardopcf"]},
    }
    (tmp_path / "upstream.json").write_text(json.dumps({"archives": pins}))
    notices = tmp_path / "notices"
    notices.mkdir()
    shared = {
        "snippet": sha(b"abcdef\n"),
        "roboto-copyright": sha(b"font licence"),
        "satdump-CHANGES": sha(b"changes"),
    }
    selection = {
        "demo": {"external": {**shared, "terms": sha(b"text"), "package": sha(b"package")}},
        "bundle": {"external": shared},
    }
    locations = {
        "snippet": {"url": RAW, "bytes": [1, 12], "join_cpp_strings": True},
        "terms": {"url": DEBIAN, "member": "debian/copyright", "sha256": sha(downloads[DEBIAN])},
        "package": {"url": "https://example.invalid/{arch}.deb"},
        "roboto-copyright": {
            "url": "https://example.invalid/font.deb",
            "bundle_member": "font/copyright",
        },
        "satdump-CHANGES": {"bundle_member": "demo/CHANGES"},
    }
    (notices / "notice-inputs.json").write_text(json.dumps(selection))
    (notices / "external-notices.json").write_text(json.dumps(locations))

    def respond(request):
        data = downloads[str(request.url)]
        if data is None:
            return httpx.Response(302, headers={"location": "http://example.invalid/"})
        return httpx.Response(200, stream=httpx.ByteStream(data))

    client = httpx.Client
    monkeypatch.setattr(fetch, "ROOT", tmp_path)
    monkeypatch.setattr(fetch.sources, "TRIMMED", {})
    monkeypatch.setattr(
        httpx, "Client", lambda **kw: client(transport=httpx.MockTransport(respond), **kw)
    )
    return tmp_path / "stage", downloads


def test_fetch_preserves_package_inputs(inputs):
    output, _ = inputs
    package = output / "arm64/demo/copyright"
    package.parent.mkdir(parents=True)
    package.write_bytes(b"prior")
    (output / "external").mkdir()
    (output / "external/package").write_bytes(b"package")
    (output / "external/roboto-copyright").write_bytes(b"font licence")
    (output / "external/satdump-CHANGES").write_bytes(b"changes")
    assert fetch.main(["--output", str(output)]) == 0
    assert package.read_bytes() == b"prior"
    assert (output / "external/package").read_bytes() == b"package"
    assert (output / "external/roboto-copyright").read_bytes() == b"font licence"
    assert (output / "external/satdump-CHANGES").read_bytes() == b"changes"
    assert (output / "upstream/demo.tgz").read_bytes() == b"source"
    assert not (output / "upstream/unused.tgz").exists()
    assert (output / "external/snippet").read_bytes() == b"abcdef\n"
    assert (output / "external/terms").read_bytes() == b"text"


@pytest.mark.parametrize("url", [ARCHIVE, RAW, DEBIAN])
def test_bad_digest_leaves_no_inputs(inputs, url):
    output, downloads = inputs
    downloads[url] = downloads[url].replace(b"a", b"b") if url == RAW else b"wrong"
    assert fetch.main(["--output", str(output)]) == 1
    assert not list(output.iterdir())


@pytest.mark.parametrize("program", ["dsd-fme-neo", "dsd-pool"])
@pytest.mark.parametrize("missing", [True, False])
def test_require_pffft_source(inputs, program, missing, capsys):
    output, downloads = inputs
    notices = output.parent / "notices/notice-inputs.json"
    selected = json.loads(notices.read_text())
    selected[program] = selected.pop("demo")
    notices.write_text(json.dumps(selected))
    lock = output.parent / "upstream.json"
    data = json.loads(lock.read_text())
    data["archives"]["demo.tgz"]["components"] = [program]
    if not missing:
        url = "https://codeload.github.com/arancormonk/pffft-neo/tar.gz/e8596da7ce2b28b325b3224bf95bcf88427aefbb"
        data["archives"]["pffft-neo.tgz"] = {
            "url": url,
            "sha256": "db95437f1deb7022cc5c551a35743e94635c6bf9e1124c6ab710a7ba727a7c09",
            "components": [program],
        }
        downloads[url] = b"substituted"
    lock.write_text(json.dumps(data))
    assert fetch.main(["--output", str(output)]) == 1
    assert "pffft-neo.tgz" in capsys.readouterr().err
    assert not list(output.iterdir())


def test_refuse_redirect(inputs):
    output, downloads = inputs
    downloads[RAW] = None
    assert fetch.main(["--output", str(output)]) == 1
    assert not list(output.iterdir())


def test_source_limit(inputs, monkeypatch):
    output, _ = inputs
    monkeypatch.setattr(fetch, "SOURCE_LIMIT", 5)
    assert fetch.main(["--output", str(output)]) == 1
    assert not list(output.iterdir())


def test_no_linked_output(inputs, tmp_path):
    output, _ = inputs
    output.mkdir()
    (output / "external").symlink_to(tmp_path, target_is_directory=True)
    assert fetch.main(["--output", str(output)]) == 1
    assert not (tmp_path / "terms").exists()
    assert not (output / "upstream/demo.tgz").exists()
