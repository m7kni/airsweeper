"""Transfer independently encrypted parts through object-scoped, expiring URLs."""

import base64
import hashlib
import http.client
import json
import os
import subprocess
import tempfile
from pathlib import Path
from urllib.parse import urlsplit

from . import bundles, progress

PART = 32 << 20


def require(ok):
    if not ok:
        raise ValueError("remote batch check failed")


def request(cfg, method, name, data=None):
    """Never follow redirects or send URLs, including signatures, to subprocesses."""
    url = urlsplit(cfg["objects"][name][method])
    require(url.hostname and url.query and not url.username and not url.fragment)
    if url.scheme == "http" and url.hostname in {"localhost", "127.0.0.1", "::1"}:
        connection = http.client.HTTPConnection(url.netloc, timeout=60)
    else:
        require(url.scheme == "https")
        connection = http.client.HTTPSConnection(url.netloc, timeout=60)
    try:
        headers = {}
        if method == "PUT" and cfg.get("azure"):
            headers["x-ms-blob-type"] = "BlockBlob"
        connection.request(method, url.path + "?" + url.query, data, headers)
        response = connection.getresponse()
        if method in ("HEAD", "DELETE") and response.status == 404:
            return None
        require(200 <= response.status < 300)
        if method == "HEAD":
            return int(response.getheader("Content-Length", "-1"))
        body = response.read(PART + 65537)
        require(len(body) <= PART + 65536)
        return body
    finally:
        connection.close()


def cms(cfg, data, *, decrypt=False):
    """Use authenticated CMS envelopes with a separate RSA certificate for each end."""
    args = (
        ["-decrypt", "-inform", "DER", "-inkey", cfg["identity"], "-passin", "pass:"]
        if decrypt
        else [
            "-encrypt",
            "-outform",
            "DER",
            "-aes-256-gcm",
            "-recip",
            cfg["recipient"],
            "-keyopt",
            "rsa_padding_mode:oaep",
            "-keyopt",
            "rsa_oaep_md:sha256",
        ]
    )
    return subprocess.run(
        ["openssl", "cms", "-binary", *args],
        input=data,
        capture_output=True,
        check=True,
        timeout=60,
    ).stdout


def sha(data):
    return hashlib.sha256(data).hexdigest()


def send(cfg, prefix, details, files):
    """Keep acknowledgements locally. Commit the encrypted index last."""
    index = {"details": details, "files": {}}
    state = Path(cfg["spool"]) / f"{prefix}.json"
    sent = progress.read(state)
    recipient = bundles.sha(Path(cfg["recipient"]))
    require(sent.setdefault("recipient", recipient) == recipient)
    count = 0
    for name, path in files.items():
        parts = []
        checksum = hashlib.sha256()
        with path.open("rb") as stream:
            while data := stream.read(PART):
                key = f"{prefix}-{count}"
                count += 1
                checksum.update(data)
                digest = sha(data)
                previous = sent.get(key)
                if previous:
                    require(previous[0] == digest)
                else:
                    require("index" not in sent)
                    sealed = cms(cfg, data)
                    request(cfg, "PUT", key, sealed)
                    sent[key] = [digest, sha(sealed)]
                    progress.write(state, sent)
                parts.append(sent[key])
        index["files"][name] = {"sha": checksum.hexdigest(), "parts": parts}
    raw = json.dumps(index, separators=(",", ":")).encode()
    require(len(raw) <= PART)
    # Retrying the final PUT must not change the pin already handed to a worker.
    if "index" in sent:
        require(sent["index"] == sha(raw))
        sealed = base64.b64decode(sent["envelope"])
    else:
        sealed = cms(cfg, raw)
        sent.update(index=sha(raw), envelope=base64.b64encode(sealed).decode())
        progress.write(state, sent)
    request(cfg, "PUT", prefix, sealed)
    return sha(sealed)


def receive(cfg, prefix, verify, destination):
    """Check the trusted index before using any filenames. Cache only verified parts."""
    sealed = request(cfg, "GET", prefix)
    if prefix == "input":
        require(sha(sealed) == cfg["pin"])
    index = json.loads(cms(cfg, sealed, decrypt=True))
    details = index["details"]
    verify(details, set(index["files"]))
    count = 0
    for name, file in index["files"].items():
        target = destination / name
        require(
            not target.is_symlink()
            and target.resolve() == target
            and target.is_relative_to(destination)
        )
        target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if target.exists():
            require(bundles.sha(target) == file["sha"])
            count += len(file["parts"])
            continue
        with tempfile.NamedTemporaryFile(dir=target.parent, delete_on_close=False) as out:
            for digest, cipher in file["parts"]:
                key = f"{prefix}-{count}"
                count += 1
                cache = Path(cfg["spool"]) / key
                if not cache.exists() or bundles.sha(cache) != cipher:
                    data = request(cfg, "GET", key)
                    require(sha(data) == cipher)
                    cache.write_bytes(data)
                block = cms(cfg, cache.read_bytes(), decrypt=True)
                require(sha(block) == digest)
                out.write(block)
            out.close()
            require(bundles.sha(Path(out.name)) == file["sha"])
            os.link(out.name, target)
    return details
