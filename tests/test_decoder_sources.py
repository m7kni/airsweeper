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

    def stage(*, stale=False, plan=False, approval=None, metadata_only=False):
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
        if plan:
            args = [
                "tools.decoder_stage",
                str(tmp_path / "manifest"),
                "--metadata",
                str(tmp_path),
            ]
            if not metadata_only:
                args.extend(["--inputs", str(tmp_path)])
            if approval is not None:
                args.extend(["--output", str(tmp_path / "out")])
                if approval:
                    args.extend(["--approved-sha256", approval])
        else:
            args = [
                "tools.decoder_sources",
                str(tmp_path / "manifest"),
                str(tmp_path / "approval"),
                str(tmp_path / "out"),
            ]
        result = subprocess.run(
            [sys.executable, "-m", *args],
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


@pytest.fixture
def staged(tmp_path, release):
    manifest, _, stage = release

    def pin(name):
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(name)
        return hashlib.sha256(name.encode()).hexdigest()

    for arch in ("amd64", "arm64"):
        for package in manifest["packages"][arch]:
            pin(f"{arch}/{package}/copyright")
    for name in ("build/decoder-build.md", "build/change.patch"):
        sha = pin(name)
        with (tmp_path / "build/decoder-build.sha256").open("a") as f:
            f.write(f"{sha}  {Path(name).name}\n")
    notices = {
        "radio": {"local": {}, "external": {"radio-terms": pin("external/radio-terms")}},
        "bundle": {"local": {"licence": pin("notices/licence")}, "external": {}},
    }
    (tmp_path / "notices/notice-inputs.json").write_text(json.dumps(notices))
    upstream = {
        "ubuntu": {"bundle": ["other=3"]},
        "archives": {
            "radio.tgz": {"components": ["radio"], "sha256": pin("upstream/radio.tgz")},
            "ardop.tgz": {"components": ["ardopcf"], "sha256": pin("upstream/ardop.tgz")},
        },
    }
    (tmp_path / "upstream.json").write_text(json.dumps(upstream))
    return stage


def test_stage_font_free_satdump(tmp_path, release, staged):
    manifest, _, _ = release
    manifest["programs"]["satdump"] = manifest["programs"].pop("radio")
    notice_path = tmp_path / "notices/notice-inputs.json"
    notices = json.loads(notice_path.read_text())
    notices["satdump"] = notices.pop("radio")
    notice_path.write_text(json.dumps(notices))
    lock = tmp_path / "upstream.json"
    upstream = json.loads(lock.read_text())
    upstream["archives"] = {
        "satdump.tgz": {"components": ["satdump"], "sha256": "1" * 64},
        "fonts-roboto.dsc": {"components": ["satdump"], "sha256": "2" * 64},
        "fonts-roboto.orig.tar.xz": {"components": ["satdump"], "sha256": "3" * 64},
    }
    lock.write_text(json.dumps(upstream))
    proposal = staged(plan=True, metadata_only=True)
    assert proposal.returncode == 0, proposal.stderr
    assert json.loads(proposal.stdout)["components"]["satdump"]["sources"] == {
        "satdump.tgz": "4e01cd47442374d4bb728063a4574fbc802ff20ffc9fd53e338765ca3396d59d",
        "fonts-roboto.dsc": "2" * 64,
        "fonts-roboto.orig.tar.xz": "3" * 64,
    }


def test_stage_requires_independent_approval(tmp_path, staged):
    result = staged(plan=True, approval="")
    assert result.returncode == 2
    assert not (tmp_path / "out").exists()


def test_stage_reviewed_selection(tmp_path, staged):
    proposal = staged(plan=True)
    assert proposal.returncode == 0, proposal.stderr
    assert not (tmp_path / "out").exists()
    plan = json.loads(proposal.stdout)
    assert plan["components"]["radio"]["sources"] == {
        "radio.tgz": hashlib.sha256(b"upstream/radio.tgz").hexdigest()
    }
    assert plan["components"]["bundle"]["ubuntu"] == ["other=3"]
    approval = hashlib.sha256(proposal.stdout.encode()).hexdigest()
    result = staged(plan=True, approval=approval)
    assert result.returncode == 0, result.stderr
    out = tmp_path / "out"
    assert json.loads((out / "index.json").read_text())["components"] == plan["components"]
    inputs = out / "inputs"
    assert (inputs / "amd64-libexample-copyright").read_text() == "amd64/libexample/copyright"
    assert (inputs / "arm64-libother-copyright").read_text() == "arm64/libother/copyright"
    assert (inputs / "radio-terms").read_text() == "external/radio-terms"
    assert (inputs / "change.patch").read_text() == "build/change.patch"
    assert not (inputs / "ardop.tgz").exists()


@pytest.mark.parametrize(
    ("path", "error"),
    [
        ("arm64/libother/copyright", "differs from approved plan"),
        ("external/radio-terms", "wrong SHA256"),
        ("build/change.patch", "wrong SHA256"),
        ("upstream/radio.tgz", "wrong SHA256"),
    ],
)
def test_stage_refuses_substitution(tmp_path, staged, path, error):
    proposal = staged(plan=True)
    assert proposal.returncode == 0, proposal.stderr
    approval = hashlib.sha256(proposal.stdout.encode()).hexdigest()
    (tmp_path / path).write_text("different")
    result = staged(plan=True, approval=approval)
    assert result.returncode == 1
    assert error in result.stderr
    assert not (tmp_path / "out").exists()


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
        ("dsd-fme", "missing D-STAR patch"),
        ("renamed-full-archive", "excluded source"),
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
        case "renamed-full-archive":
            components["radio"]["sources"]["radio.tgz"] = (
                "bc62b64672880555ca6e714068fa3efdf21df581e20fe000c65f1697fd6088f6"
            )
        case "ardopcf" | "satframe" | "dsd-fme-neo" | "rtl_433" | "dsd-fme":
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
