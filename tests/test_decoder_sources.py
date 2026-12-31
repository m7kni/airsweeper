"""Release staging with invented APT responses and reviewed inputs only."""

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest


@pytest.fixture
def release(tmp_path: Path):
    def local(name, content):
        (tmp_path / name).write_bytes(content)
        return {name: hashlib.sha256(content).hexdigest()}

    binary = {"version": "2:1.0-2+b1", "source": "example", "source_version": "2:1.0-2"}
    manifest = {
        "format": 1,
        "programs": {
            "radio": {
                "result": "candidate",
                "path": "not-for-release/radio",
                "note": "not-for-release",
                "sha256_amd64": "a" * 64,
                "sha256_arm64": "b" * 64,
            }
        },
        "packages": {
            "archive": "https://snapshot.ubuntu.com/ubuntu/20261224T000000Z/ (resolute, resolute-updates, resolute-security)",
            "amd64": {"libexample": binary},
            "arm64": {
                "example-bin": binary,
                "libother": {"version": "3", "source": "other", "source_version": "3"},
            },
        },
    }
    common = {
        "sources": {},
        "build": local("build.sh", b"exit 99"),
        "patches": {},
        "notices": local("COPYING", b"example terms"),
        "ubuntu": [],
    }
    components = {
        "bundle": common,
        "radio": {
            **common,
            "sources": local("radio.tgz", b"invented archive"),
            "patches": local("change.patch", b"invented patch"),
        },
    }
    records = []
    for name, version in [("example", "2:1.0-2"), ("other", "3")]:
        record = f"Package: {name}\nVersion: {version}\nDirectory: pool/main/{name[0]}/{name}\nChecksums-Sha256:\n"
        for ext in ("dsc", "orig.tar.xz", "debian.tar.xz"):
            filename = f"{name}.{ext}"
            content = filename.encode()
            record += f" {local(filename, content)[filename]} {len(content)} {filename}\n"
        records.append(record)
    (tmp_path / "records").write_text("\n".join(records))
    local("not-for-release", b"not-for-release")
    for command, script in {
        "apt-get": """assert '--error-on=any' in sys.argv and sys.argv[-1]=='update'
source = Path(next(arg.split('=',1)[1] for arg in sys.argv if arg.startswith('Dir::Etc::sourcelist='))).read_text()
assert 'Signed-By: /usr/share/keyrings/ubuntu-archive-keyring.gpg' in source
assert 'Types: deb-src' in source and 'Dir::Etc::sourceparts=-' in sys.argv
""",
        "apt-cache": "assert 'showsrc' in sys.argv\nprint((base/'records').read_text())",
        "curl": """url=sys.argv[-1]
assert url.startswith('https://snapshot.ubuntu.com/ubuntu/20261224T000000Z/pool/main/')
Path(sys.argv[-2]).write_bytes((base/Path(url).name).read_bytes())""",
    }.items():
        path = tmp_path / command
        path.write_text(
            f"#!{sys.executable}\nimport sys\nfrom pathlib import Path\nbase=Path(__file__).parent\n"
            + script
        )
        path.chmod(0o700)

    def stage(*, stale=False):
        raw = json.dumps(manifest).encode()
        local("manifest", raw)
        local(
            "approval",
            json.dumps(
                {
                    "manifest_sha256": hashlib.sha256(b"old" if stale else raw).hexdigest(),
                    "components": components,
                }
            ).encode(),
        )
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "tools.decoder_sources",
                str(tmp_path / "manifest"),
                str(tmp_path / "approval"),
                str(tmp_path / "out"),
            ],
            env={**os.environ, "PATH": str(tmp_path)},
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
        assert "not-for-release" not in result.stderr + result.stdout
        assert str(tmp_path) not in result.stderr + result.stdout
        return result

    return manifest, components, stage


def test_collects_exact_sources(tmp_path, release):
    _, _, stage = release
    result = stage()
    assert result.returncode == 0, result.stderr
    out = tmp_path / "out"
    index = json.loads((out / "index.json").read_text())
    assert index["packages"]["amd64/libexample"] == {
        "source": "example=2:1.0-2",
        "version": "2:1.0-2+b1",
    }
    assert index["packages"]["arm64/libother"]["source"] == "other=3"
    assert index["program_sha256"]["radio"]["arm64"] == "b" * 64
    assert set(index["ubuntu"]) == {"example=2:1.0-2", "other=3"}
    for source in index["ubuntu"]:
        for ext in ("dsc", "orig.tar.xz", "debian.tar.xz"):
            name = source.split("=")[0] + "." + ext
            assert (out / "ubuntu" / source / name).read_bytes() == name.encode()
    assert {file.name for file in (out / "inputs").iterdir()} == {
        "radio.tgz",
        "change.patch",
        "build.sh",
        "COPYING",
    }
    for role, name in [("sources", "radio.tgz"), ("patches", "change.patch")]:
        assert (
            index["components"]["radio"][role][name]
            == hashlib.sha256((out / "inputs" / name).read_bytes()).hexdigest()
        )
    for file in out.rglob("*"):
        if file.is_file():
            assert b"not-for-release" not in file.read_bytes()
            assert str(tmp_path).encode() not in file.read_bytes()


@pytest.mark.parametrize(
    ("fault", "message"),
    [
        ("radio.tgz", "missing input"),
        ("change.patch", "missing input"),
        ("COPYING", "missing input"),
        ("tamper", "wrong SHA256"),
        ("ubuntu", "wrong size or SHA256"),
        ("version", "missing Ubuntu sources"),
        ("upstream", "missing packaging source"),
        ("path", "invalid identifier"),
        ("unapproved", "need exact program approvals"),
        ("forbidden", "unexpected program selection"),
        ("wrapper", "missing matching dsd-pool wrapper"),
        ("ardopcf", "unexpected program selection"),
        ("satframe", "missing trimmed satdump.tgz"),
        ("dsd-fme-neo", "missing trimmed mbeneo.tgz"),
        ("rtl_433", "expected OpenSSL-free rtl_433"),
        ("digest", "missing arm64 digest"),
        ("stale", "approval does not match inventory"),
        ("unsigned", "retrieval failed"),
    ],
)
def test_refuses_incomplete_sources(tmp_path, release, fault, message):
    manifest, components, stage = release
    match fault:
        case "tamper":
            (tmp_path / "radio.tgz").write_bytes(b"changed")
        case "ubuntu":
            (tmp_path / "example.dsc").write_bytes(b"changed.dsc")
        case "version":
            manifest["packages"]["arm64"]["libother"]["source_version"] = "4"
        case "upstream":
            manifest["packages"]["amd64"]["libexample"] = {"version": "1", "upstream": "example"}
        case "path":
            components["radio"]["patches"] = {"../not-for-release": "1" * 64}
        case "unapproved":
            del components["radio"]
        case "forbidden":
            manifest["programs"]["dsd-neo"] = manifest["programs"]["radio"]
        case "ardopcf" | "satframe" | "dsd-fme-neo" | "rtl_433":
            manifest["programs"][fault] = manifest["programs"].pop("radio")
            components[fault] = components.pop("radio")
        case "wrapper":
            manifest["programs"]["dsd-pool"] = manifest["programs"].pop("radio")
            components["dsd-pool"] = components.pop("radio")
        case "digest":
            del manifest["programs"]["radio"]["sha256_arm64"]
        case "stale":
            pass
        case "unsigned":
            (tmp_path / "apt-get").write_text("#!/bin/sh\nexit 100\n")
        case _:
            (tmp_path / fault).unlink()
    result = stage(stale=fault == "stale")
    assert result.returncode == 1
    assert message in result.stderr
    assert not (tmp_path / "out").exists()
