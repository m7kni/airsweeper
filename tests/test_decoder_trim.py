"""Exercise the source approval command with invented GitHub-style archives."""

import gzip
import hashlib
import io
import json
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

TOOL = Path(__file__).resolve().parents[1] / "tools/decoder_trim.py"
KEEP = {
    "mbeneo.tgz": ["LICENSE", "src/tetra_extra.c", "configure"],
    "satdump.tgz": ["NOTICE", "resources/themes.cpp"],
}
DROP = {
    "mbeneo.tgz": ["src/tetra/tables/data.c"],
    "satdump.tgz": [
        "resources/fonts/font.ttf",
        "resources/fonts/other.ttf",
        "resources/themes/a",
        "resources/icon.png",
    ],
}


def stage(folder, extra=None, *, missing=None):
    pins = {}
    for name, keep in KEEP.items():
        path = folder / name
        with tarfile.open(path, "w:gz") as archive:
            for item in keep + DROP[name]:
                if item == missing:
                    continue
                member = tarfile.TarInfo("project/" + item)
                member.mode = 0o755 if item == "configure" else 0o644
                member.size = len(item)
                member.pax_headers = {"comment": "omit me"}
                archive.addfile(member, io.BytesIO(item.encode()))
            if extra and name == "satdump.tgz":
                archive.addfile(extra)
        pins[name] = {"sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
    (folder / "lock.json").write_text(json.dumps({"archives": pins}))
    return pins


def run(folder, output="public"):
    return subprocess.run(
        [sys.executable, TOOL, ".", output, "--lock", "lock.json"],
        cwd=folder,
        check=False,
        capture_output=True,
        text=True,
        timeout=10,
    )


def test_public_sources(tmp_path):
    pins = stage(tmp_path)
    first = run(tmp_path)
    assert first.returncode == 0, first.stderr
    second = run(tmp_path, "again")
    assert second.returncode == 0, second.stderr
    assert second.stdout == first.stdout
    public = tmp_path / "public"
    payload = gzip.decompress((public / "satdump.tgz").read_bytes())
    assert b"resources/fonts/font.ttf" not in payload, "SatDump font survived trimming"
    assert {p.name for p in public.iterdir()} == KEEP.keys()
    for name, expected in KEEP.items():
        raw = (public / name).read_bytes()
        assert raw == (tmp_path / "again" / name).read_bytes()
        assert json.loads(first.stdout)[name] == {
            "upstream_sha256": pins[name]["sha256"],
            "sha256": hashlib.sha256(raw).hexdigest(),
            "omitted": sorted(DROP[name]),
        }
        with tarfile.open(public / name) as archive:
            assert archive.getnames() == ["project/" + item for item in expected]
            for item in expected:
                member = archive.getmember("project/" + item)
                assert member.mode == (0o755 if item == "configure" else 0o644)
                assert not member.pax_headers
                stream = archive.extractfile(member)
                assert stream is not None and stream.read() == item.encode()
    assert run(tmp_path).returncode == 1


@pytest.mark.parametrize(
    ("path", "kind"),
    [
        ("project/../escape", tarfile.REGTYPE),
        ("/project/absolute", tarfile.REGTYPE),
        ("another/resources/icon.png", tarfile.REGTYPE),
        ("project/NOTICE", tarfile.REGTYPE),
        ("project/NOTICE/child", tarfile.REGTYPE),
        ("project/resources/themes/link", tarfile.SYMTYPE),
        ("project/link", tarfile.LNKTYPE),
        ("project/device", tarfile.CHRTYPE),
        ("project/assets/extra.TTF", tarfile.REGTYPE),
    ],
)
def test_unsafe_member_prevents_both_outputs(tmp_path, path, kind):
    member = tarfile.TarInfo(path)
    member.type = kind
    stage(tmp_path, member)
    result = run(tmp_path)
    assert result.returncode == 1 and "satdump.tgz" in result.stderr
    assert not (tmp_path / "public").exists()


def test_missing_satdump_font_prevents_both_outputs(tmp_path):
    stage(tmp_path, missing="resources/fonts/font.ttf")
    result = run(tmp_path)
    assert result.returncode == 1 and "missing SatDump font" in result.stderr
    assert not (tmp_path / "public").exists()


def test_check_pin_before_parsing(tmp_path):
    stage(tmp_path)
    (tmp_path / "mbeneo.tgz").write_bytes(b"invalid")
    result = run(tmp_path)
    assert result.returncode == 1 and "wrong SHA256: mbeneo.tgz" in result.stderr
    assert not (tmp_path / "public").exists()
