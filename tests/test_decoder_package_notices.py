"""Exercise the offline package notice command with invented text exports."""

import hashlib
import json
from pathlib import Path

import pytest

from tools import decoder_package_notices as notices


@pytest.fixture
def export(tmp_path: Path, monkeypatch):
    packages: dict = {"archive": "invented snapshot"}
    for arch in ("amd64", "arm64"):
        packages[arch] = {"toy": {"version": "1", "source": "toy-src", "source_version": "1"}}
    inventory = {"format": 1, "layout": "/opt/decoders", "packages": packages}
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps(inventory))
    packages["arm64"]["toy"]["note"] = "rebuilt"
    pins = {}
    for arch in ("amd64", "arm64"):
        base = tmp_path / arch
        share = base / "opt/decoders/root/usr/share"
        common = share / "common-licenses"
        common.mkdir(parents=True)
        doc = share / "doc/toy"
        doc.mkdir(parents=True)
        (doc / "copyright").write_bytes(b"Toy\r\nSee /usr/share/common-licenses/GPL")
        (base / "opt/decoders/manifest.json").write_text(json.dumps(inventory))
        links = []
        for alias, target in [("GFDL", "GFDL-1.3"), ("GPL", "GPL-3"), ("LGPL", "LGPL-3")]:
            (common / target).write_text(f"{arch} sample {target}")
            link = common / alias
            link.symlink_to(target)
            links.append(f"./{link.relative_to(base)} -> {target}\n")
        (tmp_path / f"{arch}.links").write_text("".join(links))
        index = tmp_path / f"{arch}.sha256"
        index.write_text(
            "".join(
                f"{hashlib.sha256(p.read_bytes()).hexdigest()}  ./{p.relative_to(base)}\n"
                for p in base.rglob("*")
                if p.is_file() and not p.is_symlink()
            )
        )
        pins[arch] = hashlib.sha256(index.read_bytes()).hexdigest()
    monkeypatch.setattr(notices, "INDEXES", pins)
    return [str(manifest), "--root", str(tmp_path), "--output", str(tmp_path / "stage")]


def test_stage_both_architectures(export, tmp_path):
    notices.main(export)
    for arch in ("amd64", "arm64"):
        result = (tmp_path / "stage" / arch / "toy/copyright").read_bytes()
        assert result.startswith(b"Toy\r\nSee /usr/share/common-licenses/GPL\n\n")
        assert b"GPL -> GPL-3\n" in result
        for target in ("GFDL-1.3", "GPL-3", "LGPL-3"):
            assert f"{arch} sample {target}".encode() in result


@pytest.mark.parametrize(
    "change",
    [
        "index",
        "notice",
        "target",
        "link",
        "links",
        "extra",
        "directory",
        "output",
        "source",
        "duplicate",
    ],
)
def test_reject_changed_export_before_staging(export, tmp_path, change):
    share = tmp_path / "arm64/opt/decoders/root/usr/share"
    common = share / "common-licenses"
    manifest = tmp_path / "manifest.json"
    if change == "index":
        (tmp_path / "arm64.sha256").write_text("different index")
    elif change == "notice":
        (share / "doc/toy/copyright").write_text("changed")
    elif change == "target":
        (common / "GPL-3").unlink()
    elif change == "link":
        (common / "GPL").unlink()
        (common / "GPL").symlink_to("../common-licenses/GPL-3")
    elif change == "links":
        (tmp_path / "arm64.links").write_text("not the original links")
    elif change == "extra":
        (share / "doc/other").mkdir()
    elif change == "directory":
        (share / "doc").rename(tmp_path / "outside")
        (share / "doc").symlink_to(tmp_path / "outside")
    elif change == "output":
        (tmp_path / "stage").mkdir()
        (tmp_path / "stage/arm64").symlink_to(tmp_path / "outside")
    elif change == "source":
        manifest.write_text(manifest.read_text().replace("toy-src", "other"))
    else:
        manifest.write_text('{"format":1,' + manifest.read_text()[1:])
    with pytest.raises(SystemExit) as error:
        notices.main(export)
    assert error.value.code == 1
    assert not (tmp_path / "stage/amd64").exists()
