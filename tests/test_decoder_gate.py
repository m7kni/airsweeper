"""Prove the offline gate with invented sources, payloads and a local Docker stand-in."""

import json
import sys
from hashlib import sha256

import pytest

pytest_plugins = ["tests.test_decoder_sources"]

CHILDREN = {"amd64": "a" * 64, "arm64": "b" * 64}


def digest(raw):
    return sha256(raw).hexdigest()


def test_gate_requires_review(tmp_path, capsys):
    from tools import decoder_gate

    assert decoder_gate.main(["example/local", str(tmp_path), str(tmp_path)]) == 1
    assert "approval" in capsys.readouterr().err


@pytest.fixture
def gate(tmp_path, release, staged, monkeypatch, capsys):
    from tools import decoder_gate

    manifest = release[0]
    manifest["layout"] = "/opt/decoders"
    radio = manifest["programs"]["radio"]
    radio.pop("note")
    radio["version"] = "1"
    for arch in CHILDREN:
        radio[f"sha256_{arch}"] = digest(arch.encode())
        (tmp_path / arch / "payload").write_text(arch)
        (tmp_path / arch / "font").write_bytes(b"plain font")
    toml = ["format = 1", 'layout = "/opt/decoders"', "[programs.radio]"]
    toml.extend(f'{key} = "{value}"' for key, value in radio.items())
    toml.extend(["[packages]", f'archive = "{manifest["packages"]["archive"]}"'])
    for arch in CHILDREN:
        for name, row in manifest["packages"][arch].items():
            toml.extend(
                [
                    f"[packages.{arch}.{name}]",
                    f'version = "{row["version"]}"',
                    f'source.name = "{row["source"]}"',
                    f'source.version = "{row["source_version"]}"',
                ]
            )
    (tmp_path / "manifest.toml").write_text("\n".join(toml))
    plan = staged(plan=True)
    assert plan.returncode == 0, plan.stderr
    assert staged(plan=True, approval=digest(plan.stdout.encode())).returncode == 0
    # The staging fixture uses compact JSON. Bind the release to the exporter bytes instead.
    index = tmp_path / "out/index.json"
    data = json.loads(index.read_bytes())
    data["manifest_sha256"] = digest(
        (json.dumps(manifest, sort_keys=True, indent=2) + "\n").encode()
    )
    index.write_text(json.dumps(data, sort_keys=True, indent=2) + "\n")
    lock = {key: data[key] for key in ("manifest_sha256", "components")}
    approval = digest((json.dumps(lock, sort_keys=True, indent=2) + "\n").encode())
    docker = tmp_path / "docker"
    docker.write_text(
        f"#!{sys.executable}\n"
        + """
from pathlib import Path
import sys
base = Path(__file__).parent
children = {"a" * 64: "amd64", "b" * 64: "arm64"}
command, *args = sys.argv[1:]
if command == "create":
    child = args[-1].removeprefix("example/local@sha256:")
    arch = children[child]
    assert "--pull=never" in args and "--platform=linux/" + arch in args
    (base / arch / "created").touch()
    print(child)
elif command == "cp":
    child, source = args[0].split(":")
    assert source == "/opt/decoders"
    root = Path(args[1]) / "decoders/root/not-for-release"
    root.mkdir(parents=True)
    (root / "radio").write_bytes((base / children[child] / "payload").read_bytes())
    for program in (base / children[child]).glob("*.program"):
        (root.parents[1] / program.stem).write_bytes(program.read_bytes())
    fonts = root.parent / "usr/share/satdump/resources/fonts"
    fonts.mkdir(parents=True)
    font = base / children[child] / "font"
    if font.is_symlink():
        (fonts / "font.ttf").symlink_to(font)
    elif font.exists():
        (fonts / "font.ttf").write_bytes(font.read_bytes())
elif command == "rm":
    (base / children[args[-1]] / "created").unlink()
else:
    raise AssertionError(command)
"""
    )
    docker.chmod(0o700)
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setattr(decoder_gate, "METADATA", tmp_path)
    monkeypatch.setattr(decoder_gate, "MANIFEST", data["manifest_sha256"])
    monkeypatch.setattr(decoder_gate, "CHILDREN", CHILDREN)
    monkeypatch.setattr(decoder_gate, "FONT_SHA256", digest(b"plain font"))
    oci = tmp_path / "raw"
    oci.write_text(
        json.dumps(
            {
                "schemaVersion": 2,
                "mediaType": "application/vnd.oci.image.index.v1+json",
                "manifests": [
                    {
                        "mediaType": "application/vnd.oci.image.manifest.v1+json",
                        "digest": "sha256:" + child,
                        "platform": {"os": "linux", "architecture": arch},
                    }
                    for arch, child in CHILDREN.items()
                ],
            }
        )
    )
    monkeypatch.setattr(decoder_gate, "INDEX", digest(oci.read_bytes()))
    args = [
        "example/local",
        str(oci),
        str(index.parent),
        "--approved-sha256",
        approval,
        "--approved-index-sha256",
        digest(index.read_bytes()),
    ]

    def run(expected):
        result = decoder_gate.main(args)
        out, err = capsys.readouterr()
        assert result == expected, out + err
        assert str(tmp_path) not in out + err and "example/local" not in out + err
        assert not list(tmp_path.glob("*/created"))
        return out, err

    return run, args, oci, index


@pytest.mark.parametrize("arch", ["amd64", "arm64"])
def test_gate_checks_both_children(gate, tmp_path, arch):
    run, _, _, _ = gate
    out, _ = run(0)
    assert "amd64" in out and "arm64" in out
    payload = tmp_path / arch / "payload"
    payload.write_text("substitution")
    assert arch in run(1)[1]
    payload.unlink()  # Copy failure must clean up the stopped container too.
    assert arch in run(1)[1]


@pytest.mark.parametrize("arch", ["amd64", "arm64"])
@pytest.mark.parametrize("name", ["ardopcf", "dsd-neo"])
def test_gate_rejects_excluded_program_outside_root(gate, tmp_path, name, arch):
    run, _, _, _ = gate
    (tmp_path / arch / "dsd-fme-neo.program").write_bytes(b"allowed")
    run(0)
    (tmp_path / arch / f"{name}.program").write_bytes(b"excluded")
    assert arch in run(1)[1]


@pytest.mark.parametrize("arch", ["amd64", "arm64"])
@pytest.mark.parametrize("fault", ["replaced", "missing", "symlink"])
def test_gate_requires_plain_font(gate, tmp_path, arch, fault):
    run, _, _, _ = gate
    font = tmp_path / arch / "font"
    if fault == "replaced":
        font.write_bytes(b"old font")
    else:
        font.unlink()
        if fault == "symlink":
            other = tmp_path / "copy"
            other.write_bytes(b"plain font")
            font.symlink_to(other)
    assert arch in run(1)[1]


@pytest.mark.parametrize("fault", ["raw", "child", "arch", "media", "extra"])
def test_gate_rejects_wrong_membership(gate, monkeypatch, fault):
    from tools import decoder_gate

    run, _, oci, _ = gate
    data = json.loads(oci.read_bytes())
    child = data["manifests"][1]
    if fault == "child":
        child["digest"] = "sha256:" + "c" * 64
    elif fault == "arch":
        child["platform"]["architecture"] = "amd64"
    elif fault == "media":
        child["mediaType"] = data["mediaType"]
    elif fault == "extra":
        data["manifests"].append(child)
    oci.write_text(json.dumps(data) + "\n")
    if fault != "raw":
        monkeypatch.setattr(decoder_gate, "INDEX", digest(oci.read_bytes()))
    run(1)


@pytest.mark.parametrize(
    "path",
    [
        "inputs/change.patch",
        "inputs/arm64-libother-copyright",
        "ubuntu/other=3/other.dsc",
        "inputs/radio.tgz",
        "extra",
    ],
)
def test_gate_checks_exact_release_files(gate, path):
    run, _, _, index = gate
    (index.parent / path).write_text("substitution")
    run(1)


def test_gate_rejects_aliased_sources(gate, tmp_path):
    run, _, _, index = gate
    source = index.parent / "inputs/radio.tgz"
    source.unlink()
    source.symlink_to(tmp_path / "upstream/radio.tgz")
    run(1)


@pytest.mark.parametrize(
    "fault", ["packages", "program_sha256", "ubuntu", "manifest_sha256", "approval", "index"]
)
def test_gate_reconciles_even_reviewed_index(gate, fault):
    run, args, _, index = gate
    if fault == "approval":
        args[-3] = "0" * 64
    elif fault == "index":
        args[-1] = "0" * 64
    else:
        data = json.loads(index.read_bytes())
        data[fault] = {}
        index.write_text(json.dumps(data))
        args[-1] = digest(index.read_bytes())
    run(1)
