"""Exercise the image commands with tiny invented model files and no GPU or network."""

import hashlib
import importlib
import io
import json
import os
import re
import runpy
import shutil
import subprocess
import sys
import tomllib
import urllib.parse
import urllib.request
from pathlib import Path

import pytest
from packaging.requirements import Requirement
from packaging.specifiers import SpecifierSet
from packaging.tags import compatible_tags, cpython_tags
from packaging.utils import parse_wheel_filename

SPEECH = Path("deploy/speech")


def _lock_entries(lock):
    """Join hashed continuations, then separate each requirement from its digests."""
    entries = []
    current = ""
    for raw in (SPEECH / lock).read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        current += line.removesuffix("\\").rstrip() + " "
        if line.endswith("\\"):
            continue
        requirement, *hashes = current.strip().split(" --hash=sha256:")
        entries.append((Requirement(requirement), hashes))
        current = ""
    assert not current, f"unterminated requirement in {lock}"
    return entries


def test_speech_interpreters(monkeypatch):
    """Both model installs need compatible CPU wheels, separate from the job interpreter."""
    stages = {}
    for line in (SPEECH / "Dockerfile").read_text().splitlines():
        if line.startswith("FROM "):
            _, image, _, stage = line.split()
            stages[stage] = stages.get(image, image)
    job = stages["runtime"].removeprefix("python:").split("-")[0]
    assert stages["job"] == stages["runtime"]
    assert job in SpecifierSet(
        tomllib.loads(Path("pyproject.toml").read_text())["project"]["requires-python"]
    )

    monkeypatch.syspath_prepend(str(SPEECH.resolve()))
    worker = runpy.run_path(str(SPEECH / "service.py"))
    for stage, lock in (("model", "runtime.lock"), ("prepare", "export.lock")):
        version = stages[stage].removeprefix("python:").split("-")[0]
        minor = version.rsplit(".", 1)[0]
        python = tuple(map(int, minor.split(".")))
        wheels = [requirement for requirement, _ in _lock_entries(lock) if requirement.url]
        assert wheels
        for requirement in wheels:
            url = requirement.url
            assert url
            path = urllib.parse.unquote(urllib.parse.urlsplit(url).path)
            tags = parse_wheel_filename(Path(path).name)[3]
            platforms = [tag.platform for tag in tags]
            supported = set(cpython_tags(python, platforms=platforms))
            supported.update(compatible_tags(python, platforms=platforms))
            assert tags & supported, f"{stage} Python incompatible with {lock}"
        if stage == "model":
            assert worker["PYTHON"] == f"/opt/model/bin/python{minor}"


@pytest.mark.parametrize("lock", ("runtime.lock", "export.lock"))
def test_speech_install_requires_hashes(lock):
    dockerfile = (SPEECH / "Dockerfile").read_text().splitlines()
    [command] = [
        line
        for line in dockerfile
        if line.startswith("RUN uv pip install") and f"-r {lock}" in line
    ]
    assert "--require-hashes" in command.split("&&", 1)[0]


@pytest.mark.parametrize("lock", ("runtime.lock", "export.lock", "nvidia.lock"))
def test_speech_locks_have_complete_sha256_hashes(lock):
    entries = _lock_entries(lock)
    assert entries
    for requirement, hashes in entries:
        assert hashes, f"{requirement.name} has no SHA-256 hash in {lock}"
        for digest in hashes:
            assert re.fullmatch(r"[0-9a-f]{64}", digest), (
                f"invalid SHA-256 hash for {requirement.name} in {lock}"
            )


@pytest.fixture
def models(tmp_path, monkeypatch):
    script = tmp_path / "models.py"
    shutil.copyfile(SPEECH / "models.py", script)
    files = {
        "cohere/tokenizer.json": b"processor",
        "cohere/model.safetensors": b"original weights",
        "cohere-nano/model.safetensors": b"small weights",
        "ir/encoder.bin": b"quantised weights",
        "original/config.json": b"source",
    }
    (tmp_path / "sources.sha256").write_text(
        "".join(f"{hashlib.sha256(value).hexdigest()}  {name}\n" for name, value in files.items())
    )

    def fetch(url, timeout):
        name = url.rsplit("/", 1)[-1]
        if "cohere-transcribe-2.0-nano/" in url:
            return io.BytesIO(files["cohere-nano/" + name])
        return io.BytesIO(next(value for path, value in files.items() if path.endswith("/" + name)))

    monkeypatch.setattr(urllib.request, "urlopen", fetch)
    exporter = tmp_path / "optimum-cli"
    exporter.write_text(
        f"#!{sys.executable}\n"
        + """
from pathlib import Path
import sys
assert sys.argv[1:] == ["export", "openvino", "--model", "original", "--task",
    "automatic-speech-recognition-with-past", "--weight-format", "int8", "atc"]
assert Path("original/config.json").read_bytes() == b"source"
root = Path("atc")
root.mkdir()
for stem in ("encoder_model", "decoder_model", "tokenizer", "detokenizer"):
    for extension in ("xml", "bin"):
        (root / f"openvino_{stem}.{extension}").write_bytes(b"exported")
for name in ("config", "generation_config", "preprocessor_config"):
    (root / f"{name}.json").write_bytes(b"{}")
"""
    )
    exporter.chmod(0o700)
    monkeypatch.setenv("PATH", str(tmp_path))
    return script, tmp_path / "ready"


def _run(script, action, directory, *options):
    previous = os.umask(0o077)
    try:
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(sys, "argv", [str(script), action, str(directory), *options])
            runpy.run_path(str(script), run_name="__main__")
    finally:
        os.umask(previous)


def test_prepare_and_check_models(models, capsys):
    script, directory = models
    _run(script, "prepare", directory)
    assert not (directory / "original").exists()
    assert (directory / "cohere/tokenizer.json").read_bytes() == b"processor"
    assert (directory / "cohere/encoder.bin").read_bytes() == b"quantised weights"
    receipt = json.loads((directory / "models.json").read_text())
    assert receipt["licences"]["original"][2] == "mit"
    assert receipt["licences"]["cohere"][2] == "apache-2.0"
    assert receipt["licences"]["ir"][2] == "apache-2.0"
    # Verify in a fresh interpreter without the fake downloader or exporter.
    subprocess.run([sys.executable, script, "verify", directory], check=True, timeout=10)
    with pytest.raises(SystemExit, match="1"):
        _run(script, "prepare", directory)
    assert "new model directory" in capsys.readouterr().err
    (directory / "atc/openvino_decoder_model.bin").write_bytes(b"changed")
    with pytest.raises(SystemExit, match="1"):
        _run(script, "verify", directory)
    assert "checksum" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("model", "folder", "content"),
    [
        ("cohere-transcribe-2", "cohere", b"original weights"),
        ("cohere-transcribe-2-nano", "cohere-nano", b"small weights"),
    ],
)
def test_nvidia_model_selection_and_pins(models, model, folder, content, capsys):
    script, directory = models
    flags = ["--backend", "nvidia", "--model", model]
    _run(script, "prepare", directory, *flags)
    assert {p.name for p in directory.iterdir()} == {folder, "models.json"}
    weights = directory / folder / "model.safetensors"
    assert weights.read_bytes() == content
    receipt = directory / "models.json"
    metadata = json.loads(receipt.read_text())
    assert list(metadata["licences"]) == [folder]
    subprocess.run([sys.executable, script, "verify", directory, *flags], check=True, timeout=10)
    weights.write_bytes(b"changed")
    metadata["sha256"][folder + "/model.safetensors"] = hashlib.sha256(b"changed").hexdigest()
    receipt.write_text(json.dumps(metadata, sort_keys=True, indent=2) + "\n")
    with pytest.raises(SystemExit, match="1"):
        _run(script, "verify", directory, *flags)
    assert "model checksum mismatch" in capsys.readouterr().err


def test_nvidia_image_smoke_without_runtime(monkeypatch, tmp_path):
    from types import SimpleNamespace

    from airsweeper import listen_transcribe

    monkeypatch.syspath_prepend(str(SPEECH.resolve()))
    main = runpy.run_path(str(SPEECH / "service.py"))["main"]
    # Stand in for the two image interpreters and the bundled MP3 reader. No
    # third-party packages, model volume, card or database in the smoke run.
    python = tmp_path / "python"
    python.write_text(
        f"#!{sys.executable} -S\nimport sys\nsys.version_info = (3, 12, 16)\nexec(sys.argv[3])\n"
    )
    python.chmod(0o700)
    monkeypatch.setitem(main.__globals__, "PYTHON", str(python))
    monkeypatch.setattr(sys, "argv", ["service.py", "--backend", "nvidia", "--smoke"])
    monkeypatch.setitem(main.__globals__, "sys", SimpleNamespace(version_info=(3, 15, 3)))
    monkeypatch.setattr(listen_transcribe, "_pcm", lambda data, rate: SimpleNamespace(size=1))
    main()


@pytest.fixture
def runtime(models, monkeypatch, tmp_path):
    _, volume = models
    volume.mkdir(mode=0o700)
    monkeypatch.syspath_prepend(str(SPEECH.resolve()))
    model_tool = importlib.import_module("models")
    monkeypatch.setattr(model_tool, "PINS", tmp_path / "sources.sha256")
    monkeypatch.setattr(model_tool, "urlopen", urllib.request.urlopen)
    tool = importlib.import_module("nvidia_runtime")
    lock = tmp_path / "nvidia.lock"
    lock.write_text("torch==1.0 --hash=sha256:" + "a" * 64 + "\n")
    monkeypatch.setattr(tool, "LOCK", lock)
    monkeypatch.setattr(tool, "VOLUME", volume)
    python = tmp_path / "python"
    python.write_text(
        f"#!{sys.executable} -S\nimport sys\nsys.dont_write_bytecode=True\n"
        f"sys.path.insert(0, {str(volume / 'current/packages')!r})\n"
        "sys.version_info=(3,12,16)\nindex=sys.argv.index('-c')\ncode=sys.argv[index+1]\n"
        "sys.argv=sys.argv[index+1:]\nexec(code)\n"
    )
    python.chmod(0o700)
    monkeypatch.setattr(tool, "PYTHON", str(python))
    # The only installer on PATH produces invented packages and metadata. The
    # actual setup and worker still run both native alignment and card probes.
    packages = tmp_path / "standins"
    packages.mkdir()
    (packages / "torch-1.0.dist-info").mkdir()
    (packages / "torch-1.0.dist-info/METADATA").write_text("Name: torch\nVersion: 1.0\n")
    (packages / "accelerate.py").touch()
    (packages / "transformers.py").touch()
    (packages / "torchaudio").mkdir()
    (packages / "torchaudio/functional.py").write_text(
        "def forced_align(x, y): return [1], [2]\ndef merge_tokens(x, y): return x==1 and y==2\n"
    )
    (packages / "torch.py").write_text(
        """import os
class version: cuda = 'stand-in'
def zeros(*args): return 0
def tensor(value): return value
class cuda:
    def device_count(): return int(os.environ['COUNT'])
    def is_bf16_supported(including_emulation): return including_emulation or os.environ['BF16']=='yes'
    def mem_get_info(): return int(os.environ['FREE']), 100
"""
    )
    installer = tmp_path / "uv"
    installer.write_text(
        f"#!{sys.executable}\nimport shutil,sys\n"
        "assert '--require-hashes' in sys.argv and '--only-binary' in sys.argv\n"
        f"shutil.copytree({str(packages)!r}, sys.argv[sys.argv.index('--target')+1])\n"
    )
    installer.chmod(0o700)
    previous = os.umask(0o077)
    try:
        yield tool
    finally:
        os.umask(previous)


def _setup(tool, monkeypatch, *flags):
    monkeypatch.setattr(
        sys, "argv", ["nvidia_runtime.py", "--model", "cohere-transcribe-2-nano", *flags]
    )
    tool.main()


def test_nvidia_private_setup(runtime, monkeypatch, tmp_path, capsys):
    current = runtime.VOLUME / "current"
    with pytest.raises(SystemExit, match="2"):
        _setup(runtime, monkeypatch)
    error = capsys.readouterr().err
    assert "--accept-nvidia-licences" in error and "docs.nvidia.com" in error
    assert not current.exists()
    runtime.VOLUME.chmod(0o755)
    with pytest.raises(SystemExit, match="1"):
        _setup(runtime, monkeypatch, "--accept-nvidia-licences")
    assert "mode 700" in capsys.readouterr().err
    runtime.VOLUME.chmod(0o700)
    alignment = tmp_path / "standins/torchaudio/functional.py"
    good = alignment.read_bytes()
    alignment.write_text("raise ImportError\n")
    with pytest.raises(SystemExit, match="1"):
        _setup(runtime, monkeypatch, "--accept-nvidia-licences")
    assert "alignment" in capsys.readouterr().err and not current.exists()
    alignment.write_bytes(good)
    _setup(runtime, monkeypatch, "--accept-nvidia-licences")
    assert (current / "cohere-nano/model.safetensors").read_bytes() == b"small weights"
    assert not (current / "cohere").exists()
    (tmp_path / "uv").unlink()
    monkeypatch.setattr(
        runtime.models, "urlopen", lambda *a, **kw: pytest.fail("unexpected download")
    )
    _setup(runtime, monkeypatch, "--accept-nvidia-licences")
    (current / "packages/torch.py").write_text("raise RuntimeError\n")
    with pytest.raises(SystemExit, match="1"):
        _setup(runtime, monkeypatch, "--accept-nvidia-licences")
    assert "runtime checksum mismatch" in capsys.readouterr().err


def test_nvidia_service(runtime, monkeypatch, tmp_path):
    from airsweeper.listen.openvino_job import _options

    flags = ["--backend", "nvidia", "--model", "cohere-transcribe-2-nano"]
    directory = runtime.VOLUME / "current"
    main = runpy.run_path(str(SPEECH / "service.py"))["main"]
    dsn = tmp_path / "dsn"
    dsn.write_text("invented")
    dsn.chmod(0o600)
    monkeypatch.setenv("SPEECH_PREFIX", "/saved")
    argv = ["service.py", *flags, "--word-timestamps", "--watch"]
    monkeypatch.setattr(sys, "argv", argv)
    monkeypatch.setitem(main.__globals__, "ROOTS", [("SPEECH_PREFIX", tmp_path)])
    monkeypatch.setitem(main.__globals__, "DSN", dsn)
    monkeypatch.setitem(main.__globals__, "MODELS", runtime.VOLUME)
    monkeypatch.setitem(main.__globals__, "PYTHON", runtime.PYTHON)
    commands = []
    monkeypatch.setattr(os, "execv", lambda executable, command: commands.append(command))
    with pytest.raises(SystemExit, match="missing NVIDIA runtime"):
        main()
    _setup(runtime, monkeypatch, "--accept-nvidia-licences")
    monkeypatch.setattr(sys, "argv", argv)
    metadata = directory / "packages/torch-1.0.dist-info/METADATA"
    original = metadata.read_bytes()
    metadata.write_text("Name: torch\nVersion: 1.1\n")
    with pytest.raises(SystemExit, match="versions"):
        main()
    metadata.write_bytes(original)
    for count, bf16, free, message in [
        (0, "yes", 100, "one accessible"),
        (2, "yes", 100, "one accessible"),
        (1, "no", 100, "native BF16"),
        (1, "yes", 1, "card memory"),
        (1, "yes", "unknown", "CUDA"),
    ]:
        monkeypatch.setenv("COUNT", str(count))
        monkeypatch.setenv("BF16", bf16)
        monkeypatch.setenv("FREE", str(free))
        with pytest.raises(SystemExit, match=message):
            main()
    assert not commands
    monkeypatch.setenv("FREE", "100")
    main()
    [command] = commands
    assert command[1:3] == ["-m", "airsweeper.listen.openvino_job"]
    args = _options(command[3:])
    assert args.backend == "nvidia" and args.model == "cohere-transcribe-2-nano"
    assert args.word_timestamps and args.watch and args.models == directory
    (directory / "cohere-nano/model.safetensors").unlink()
    with pytest.raises(SystemExit, match="checksum"):
        main()


def test_bad_download_never_published(models, monkeypatch, capsys):
    script, directory = models
    monkeypatch.setattr(urllib.request, "urlopen", lambda url, timeout: io.BytesIO(b"bad"))
    with pytest.raises(SystemExit, match="1"):
        _run(script, "prepare", directory)
    assert "download checksum mismatch" in capsys.readouterr().err
    assert not directory.exists()


def test_mounts_block_missing_device_and_audio(monkeypatch, tmp_path):
    monkeypatch.syspath_prepend(str(SPEECH.resolve()))
    monkeypatch.delenv("SPEECH_RENDER", raising=False)
    mounts = runpy.run_path(str(SPEECH / "service.py"))["mounts"]
    with pytest.raises(SystemExit, match="render node"):
        mounts()
    monkeypatch.setenv("SPEECH_RENDER", "/dev/dri/renderD9999")
    monkeypatch.setenv("SPEECH_PREFIX", "/stored")
    monkeypatch.setenv("SPEECH_OLDER_PREFIX", "/past")
    monkeypatch.setattr(Path, "is_char_device", lambda path: True)
    monkeypatch.setattr(os, "access", lambda path, mode: path != tmp_path / "older")
    (tmp_path / "older").mkdir()
    roots = (("SPEECH_PREFIX", tmp_path), ("SPEECH_OLDER_PREFIX", tmp_path / "older"))
    with pytest.raises(SystemExit, match="Unreadable audio folder"):
        mounts(roots)
