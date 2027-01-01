"""Exercise the moving tag with an offline registry stand-in."""

import hashlib
import json
import os
import re
import shlex
import shutil
import socket
import struct
import subprocess
import tarfile
from http.server import BaseHTTPRequestHandler, HTTPSServer
from pathlib import Path
from threading import Thread

import pytest


@pytest.mark.parametrize(
    ("main", "speech", "result"),
    [
        ("aa", "a", "publish"),
        ("bb", "a", "stale"),
        ("ab", "a", "reject"),
        ("aa", "b", "reject"),
        ("", "a", "reject"),
    ],
)
@pytest.mark.parametrize("tag", ["speech", "speech-nvidia-test", "speech-nvidia", "main"])
def test_speech_publish(tmp_path: Path, main: str, speech: str, result: str, tag: str) -> None:
    if tag in {"main", "speech-nvidia-test"}:
        result = "reject"

    def image(revision: str) -> dict:
        return {"config": {"Labels": {"org.opencontainers.image.revision": revision * 40}}}

    registry = "ghcr.io/example/invented"
    digest = "sha256:" + "c" * 64
    for tool, script in {
        "docker": """case "$*" in
            *:main) echo "$MAIN" ;;
            *"@$DIGEST") echo "$SPEECH" ;;
            *) exit 1 ;;
        esac""",
        "oras": 'echo "$@" >> "$HOME/tags"',
    }.items():
        path = tmp_path / tool
        path.write_text("#!/bin/sh\n" + script + "\n")
        path.chmod(0o755)
    run = subprocess.run(
        ["just", "speech-promote"],
        env={
            "PATH": f"{tmp_path}:{os.environ['PATH']}",
            "HOME": str(tmp_path),
            "IMAGE": registry,
            "SPEECH_TAG": tag,
            "DIGEST": digest,
            "GITHUB_SHA": "a" * 40,
            "MAIN": json.dumps({str(i): image(rev) for i, rev in enumerate(main)}),
            "SPEECH": json.dumps(image(speech)),
        },
        check=False,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert (run.returncode == 0) == (result != "reject"), f"{tag}: expected {result}: {run.stderr}"
    tags = tmp_path / "tags"
    if result == "publish":
        assert tags.read_text().splitlines() == [f"tag {registry}@{digest} {tag}"], (
            "wrong speech tag"
        )
    else:
        assert not tags.exists()


@pytest.mark.parametrize(
    ("tag", "scenario"),
    [
        ("speech-nvidia", "reset_once"),
        ("speech", "success"),
        ("speech-nvidia", "wrong_digest"),
        ("speech-nvidia", "reset_always"),
    ],
)
def test_speech_sources(tmp_path: Path, tag: str, scenario: str) -> None:
    """Fetch through real curl over local TLS; only Docker's notice and apt output is faked."""
    cert = tmp_path / "cert.pem"
    key = tmp_path / "key.pem"
    env = {
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "HOME": str(tmp_path),
        "SPEECH_TAG": tag,
        "CURL_CA_BUNDLE": str(cert),
    }

    for name in ("justfile", "LICENSE", "THIRD_PARTY.md", "README.md", "pyproject.toml", "uv.lock"):
        shutil.copy(name, tmp_path)
    speech = tmp_path / "deploy/speech"
    shutil.copytree("deploy/speech", speech, ignore=shutil.ignore_patterns("__pycache__"))
    (tmp_path / "src").mkdir()
    (tmp_path / "src/worker.py").touch()
    subprocess.run(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-days",
            "1",
            "-subj",
            "/CN=fixture",
            "-addext",
            "subjectAltName=IP:127.0.0.1",
            "-out",
            str(cert),
            "-keyout",
            str(key),
        ],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        check=True,
        timeout=10,
    )
    filename = "ffmpeg-fixture.tar.xz"
    body = b"fixture"
    requests: list[str] = []

    class Source(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            requests.append(self.path)
            if scenario == "reset_always" or (scenario == "reset_once" and len(requests) == 1):
                self.connection.setsockopt(
                    socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0)
                )
                return
            payload = b"wrong bytes" if scenario == "wrong_digest" else body
            self.send_response(200)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    class Upstream(HTTPSServer):
        def shutdown_request(self, request) -> None:
            # Close directly so SO_LINGER can reset the connection instead of sending a FIN.
            self.close_request(request)

    # The comparator pins FFmpeg in the Dockerfile; the fix shares a downloader.
    pin = speech / "fetch-ffmpeg.sh"
    if not pin.exists():
        pin = speech / "Dockerfile"
    with Upstream(("127.0.0.1", 0), Source, certfile=str(cert), keyfile=str(key)) as upstream:
        url = f"https://127.0.0.1:{upstream.server_port}/{filename}"
        text, urls = re.subn(
            r"https://ffmpeg\.org/releases/ffmpeg-[\d.]+\.tar\.xz", url, pin.read_text()
        )
        text, sums = re.subn(
            r"(?:(?<=^sum=)|(?<=ADD --checksum=sha256:))[\da-f]{64}",
            hashlib.sha256(body).hexdigest(),
            text,
            flags=re.MULTILINE,
        )
        assert urls == sums == 1
        pin.write_text(text)
        result = _collect_speech_sources(tmp_path, env, upstream)

    assert requests and set(requests) == {f"/{filename}"}, result.stderr
    stale = tmp_path / "dist/speech"
    bundle = tmp_path / "dist/speech-sources.tar"
    if scenario in {"wrong_digest", "reset_always"}:
        assert result.returncode != 0
        if scenario == "wrong_digest":
            assert "checksum did NOT match" in result.stderr
        else:
            assert 2 <= len(requests) <= 4
        assert not bundle.exists()
        assert not (stale / filename).exists()
        assert not (stale / "notices.tar").exists()
        return

    assert result.returncode == 0, f"Speech source download did not recover: {result.stderr}"
    assert len(requests) == (2 if scenario == "reset_once" else 1)
    with tarfile.open(bundle) as archive:
        files = {Path(item.name).name: item for item in archive if item.isfile()}
        assert ("debian.tar" in files) == (tag == "speech"), "wrong speech source packages"
        assert "notices.tar" in files
        assert not {"runtime.whl", "model.safetensors"} & files.keys()
        source = archive.extractfile(files[filename])
        assert source is not None and source.read() == body
        build = archive.extractfile(files["build.tar"])
        assert build is not None
        with tarfile.open(fileobj=build) as sources:
            assert not any(
                name.endswith((".whl", ".safetensors", ".bin")) for name in sources.getnames()
            )
            for member_path in (
                pin,
                *(
                    speech / name
                    for name in (
                        "nvidia.lock",
                        "nvidia_runtime.py",
                        "sources.sha256",
                        "runtime.lock",
                    )
                ),
            ):
                member = sources.extractfile(str(member_path.relative_to(tmp_path)))
                assert member is not None and member.read() == member_path.read_bytes()


def _collect_speech_sources(
    tmp_path: Path, env: dict[str, str], upstream: HTTPSServer
) -> subprocess.CompletedProcess[str]:
    def run(*args: str) -> None:
        subprocess.run(args, cwd=tmp_path, env=env, check=True, timeout=15)

    run("git", "init", "-q")
    run(
        "git",
        "add",
        "--",
        "deploy",
        "src",
        "LICENSE",
        "THIRD_PARTY.md",
        "README.md",
        "pyproject.toml",
        "uv.lock",
    )
    run(
        "git",
        "-c",
        "user.name=fixture",
        "-c",
        "user.email=fixture",
        "commit",
        "-qm",
        "fixture",
    )
    docker = tmp_path / "docker"
    docker.write_text("#!/bin/sh\nset -eu\ntar -cf - LICENSE\n")
    docker.chmod(0o755)
    stale = tmp_path / "dist/speech"
    stale.mkdir(parents=True)
    (stale / "runtime.whl").touch()
    (stale / "model.safetensors").touch()
    thread = Thread(target=upstream.serve_forever, kwargs={"poll_interval": 0.05})
    thread.start()
    try:
        return subprocess.run(
            ["just", "speech-sources"],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
    finally:
        upstream.shutdown()
        thread.join()


BUNDLE_SIGNATURE = "https://sigstore.dev/cosign/sign/v1"


@pytest.mark.parametrize(
    ("predicate", "repository", "hash_digit", "accepted"),
    [
        (BUNDLE_SIGNATURE, "invented", "a", True),
        (BUNDLE_SIGNATURE, "other", "a", False),
        (BUNDLE_SIGNATURE, "invented", "b", False),
        ("cosign container image signature", "invented", "a", False),
        ("https://slsa.dev/provenance/v1", "invented", "a", False),
    ],
)
def test_speech_signature(predicate: str, repository: str, hash_digit: str, accepted: bool) -> None:
    # Cosign v3 verify transforms each verified bundle into a critical section.
    # Run only the workflow's jq command, never its signing or registry steps.
    workflow = Path(".github/workflows/publish.yml").read_text()
    verify = workflow.split("cosign verify ", 1)[1]
    arguments, expression, _ = verify.split("jq ", 1)[1].split("'", 2)
    digest = "sha256:" + "a" * 64
    args = arguments.replace("$IMAGE", "ghcr.io/example/invented").replace("$DIGEST", digest)
    critical = {
        "type": predicate,
        "identity": {"docker-reference": f"ghcr.io/example/{repository}@{digest}"},
        "image": {"docker-manifest-digest": "sha256:" + hash_digit * 64},
    }
    result = subprocess.run(
        ["jq", *shlex.split(args), expression],
        input=json.dumps([{"critical": critical}]),
        capture_output=True,
        text=True,
        check=False,
        timeout=5,
    )
    assert result.returncode == (0 if accepted else 1), (
        "unexpected signature verdict: " + result.stdout + result.stderr
    )
