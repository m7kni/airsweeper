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
        bundle = share / "doc/bundle-sources"
        (bundle / "roboto").mkdir(parents=True)
        (bundle / "roboto/copyright").write_bytes(b"Sample font terms\r\n")
        (bundle / "satdump").mkdir()
        (bundle / "satdump/CHANGES").write_bytes(b"Sample font replacement\n")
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
    originals = tmp_path / "originals"
    locations = {}
    hashes = {
        "roboto-copyright": hashlib.sha256(b"Sample font terms\r\n").hexdigest(),
        "satdump-CHANGES": hashlib.sha256(b"Sample font replacement\n").hexdigest(),
    }
    names = {"toy", *(f"extra-{i}" for i in range(6))}
    for package in names:
        name = f"{package}-copyright"
        locations[name] = {
            "url": "sample_{arch}.deb",
            "member": f"usr/share/doc/{package}/copyright",
            "sha256": {"amd64": "1" * 64, "arm64": "2" * 64},
        }
        data = (
            b"Toy\r\nSee /usr/share/common-licenses/GPL"
            if package == "toy"
            else f"Sample {package}\r\n".encode()
        )
        hashes[name] = hashlib.sha256(data).hexdigest()
        if package != "toy":
            for arch in ("amd64", "arm64"):
                (originals / arch).mkdir(parents=True, exist_ok=True)
                (originals / arch / name).write_bytes(data)
    (tmp_path / "external-notices.json").write_text(json.dumps(locations))
    (tmp_path / "notice-inputs.json").write_text(json.dumps({"sample": {"external": hashes}}))
    monkeypatch.setattr(notices, "METADATA", tmp_path)
    monkeypatch.setattr(notices, "ORIGINALS", names)
    return [
        str(manifest),
        "--root",
        str(tmp_path),
        "--originals",
        str(originals),
        "--output",
        str(tmp_path / "stage"),
    ]


def test_stage_both_architectures(export, tmp_path):
    external = tmp_path / "stage/external"
    external.mkdir(parents=True)
    (external / "other").write_bytes(b"fetched earlier")
    notices.main(export)
    expected = {f"extra-{i}-copyright": f"Sample extra-{i}\r\n".encode() for i in range(6)}
    expected["toy-copyright"] = b"Toy\r\nSee /usr/share/common-licenses/GPL"
    expected["roboto-copyright"] = b"Sample font terms\r\n"
    expected["satdump-CHANGES"] = b"Sample font replacement\n"
    assert {f.name: f.read_bytes() for f in external.iterdir()} == {
        **expected,
        "other": b"fetched earlier",
    }
    notices.main([*export[:-1], str(tmp_path / "repeat")])
    assert {f.name: f.read_bytes() for f in (tmp_path / "repeat/external").iterdir()} == expected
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
        "missing-original",
        "wrong-original",
        "linked-original",
        "existing-original",
        "external-link",
        "conflict",
        "member",
        "bundle-pin",
        "bundle-arch",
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
    elif change == "duplicate":
        manifest.write_text('{"format":1,' + manifest.read_text()[1:])
    elif change == "missing-original":
        export = export[:3] + export[5:]
    elif change == "wrong-original":
        (tmp_path / "originals/arm64/extra-0-copyright").write_bytes(b"wrong")
    elif change == "linked-original":
        (tmp_path / "originals/arm64").rename(tmp_path / "outside")
        (tmp_path / "originals/arm64").symlink_to(tmp_path / "outside")
    elif change == "existing-original":
        (tmp_path / "stage/external").mkdir(parents=True)
        (tmp_path / "stage/external/toy-copyright").write_bytes(b"existing")
    elif change == "external-link":
        (tmp_path / "stage").mkdir()
        (tmp_path / "stage/external").symlink_to(tmp_path)
    elif change == "bundle-pin":
        path = tmp_path / "notice-inputs.json"
        inputs = json.loads(path.read_text())
        inputs["sample"]["external"]["roboto-copyright"] = "f" * 64
        path.write_text(json.dumps(inputs))
    elif change == "bundle-arch":
        changes = share / "doc/bundle-sources/satdump/CHANGES"
        old = hashlib.sha256(changes.read_bytes()).hexdigest()
        changes.write_bytes(b"Different replacement")
        index = tmp_path / "arm64.sha256"
        index.write_text(
            index.read_text().replace(old, hashlib.sha256(changes.read_bytes()).hexdigest())
        )
        notices.INDEXES["arm64"] = hashlib.sha256(index.read_bytes()).hexdigest()
    elif change == "conflict":
        path = tmp_path / "notice-inputs.json"
        inputs = json.loads(path.read_text())
        inputs["other"] = {"external": {"toy-copyright": "a" * 64}}
        path.write_text(json.dumps(inputs))
    else:
        path = tmp_path / "external-notices.json"
        path.write_text(path.read_text().replace("doc/toy", "doc/../toy"))
    with pytest.raises(SystemExit) as error:
        notices.main(export)
    assert error.value.code == 1
    assert not (tmp_path / "stage/amd64").exists()
