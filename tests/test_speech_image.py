"""Exercise the image commands with tiny invented model files and no GPU or network."""

import hashlib
import io
import json
import os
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
        wheels = [line for line in (SPEECH / lock).read_text().splitlines() if " @ " in line]
        assert wheels
        for line in wheels:
            url = Requirement(line).url
            assert url
            path = urllib.parse.unquote(urllib.parse.urlsplit(url).path)
            tags = parse_wheel_filename(Path(path).name)[3]
            platforms = [tag.platform for tag in tags]
            supported = set(cpython_tags(python, platforms=platforms))
            supported.update(compatible_tags(python, platforms=platforms))
            assert tags & supported, f"{stage} Python incompatible with {lock}"
        if stage == "model":
            assert worker["PYTHON"] == f"/opt/model/bin/python{minor}"


@pytest.fixture
def models(tmp_path, monkeypatch):
    script = tmp_path / "models.py"
    shutil.copyfile(SPEECH / "models.py", script)
    files = {
        "cohere/tokenizer.json": b"processor",
        "cohere/model.safetensors": b"original weights",
        "ir/encoder.bin": b"quantised weights",
        "original/config.json": b"source",
    }
    (tmp_path / "sources.sha256").write_text(
        "".join(f"{hashlib.sha256(value).hexdigest()}  {name}\n" for name, value in files.items())
    )

    def fetch(url, timeout):
        name = url.rsplit("/", 1)[-1]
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


def _run(script, action, directory):
    previous = os.umask(0o077)
    try:
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(sys, "argv", [str(script), action, str(directory)])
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
