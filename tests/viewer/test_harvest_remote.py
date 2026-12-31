"""An invented recording through a disposable S3 object API and a separate worker."""

import json
import os
import secrets
import shlex
import shutil
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from airsweeper.harvest import bundles, cluster, leases, recording
from tests.test_harvest_cluster import example

pytest_plugins = ["tests.test_listen_search"]


@pytest.fixture
def objects():
    store = {}
    interrupted = set()

    class Bucket(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def serve(self):
            url = urlsplit(self.path)
            name = Path(url.path).name
            status = 200
            body = b""
            if url.query != "ticket=" + self.command:
                status = 403
            elif (self.command, name) in interrupted:
                status = 503
                interrupted.remove((self.command, name))
            elif self.command == "PUT":
                store[name] = self.rfile.read(int(self.headers["Content-Length"]))
            elif self.command == "DELETE":
                store.pop(name, None)
                status = 204
            elif name in store:
                body = store[name]
            else:
                status = 404
            self.send_response(status)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if self.command == "GET":
                self.wfile.write(body)

        do_GET = do_HEAD = do_PUT = do_DELETE = serve

    with HTTPServer(("127.0.0.1", 0), Bucket) as server:
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}/bucket", store, interrupted
        finally:
            server.shutdown()
            thread.join(timeout=5)


def certificate(folder):
    folder.mkdir()
    key, cert = folder / "identity", folder / "recipient"
    subprocess.run(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-noenc",
            "-keyout",
            str(key),
            "-out",
            str(cert),
            "-subj",
            "/CN=invented",
        ],
        capture_output=True,
        check=True,
        timeout=20,
    )
    return str(key), str(cert)


def test_object_round_trip(postgres, objects, tmp_path):
    pg, dsn = postgres
    endpoint, store, interrupted = objects
    source = tmp_path / "samples"
    source.mkdir()
    entry = example(source, 2)
    plan = tmp_path / "plan"
    plan.write_text(json.dumps(entry))
    results = tmp_path / "results"
    results.mkdir()
    settings = tmp_path / "settings"
    node = {
        "node": "remote",
        "release": "invented",
        "dsn_file": str(dsn),
        "plan": str(plan),
        "results": str(results),
        "spool": str(tmp_path / "cluster-spool"),
        "workers": 1,
        "threads": 2,
        "budget_mib": 1024,
        "lease_seconds": 600,
        "floor_bytes": 0,
        "result_floor_bytes": 0,
        "copy_slots": 1,
    }
    settings.write_text(json.dumps(node))
    cluster.command([str(settings), "seed"])
    cluster.command([str(settings), "resume", "--all"])
    key, _ = leases.read_plan(plan, "invented")
    local = tmp_path / "reference"
    recording.record(node, entry, local, local)
    home_key, home_cert = certificate(tmp_path / "home")
    worker_key, worker_cert = certificate(tmp_path / "worker")
    shared = {"deadline": int(time.time()) + 300, "image": "sha256:" + "a" * 64}
    names = [
        "input",
        "input-0",
        "input-1",
        "output",
        "progress",
        *(f"output-{i}" for i in range(16)),
    ]

    def tickets(worker):
        urls = {}
        for name in names:
            method = "GET" if name.startswith("input") == worker else "PUT"
            methods = [method] if worker else [method, "HEAD", "DELETE"]
            urls[name] = {verb: f"{endpoint}/{name}?ticket={verb}" for verb in methods}
        return urls

    home = dict(
        shared,
        settings=str(settings),
        identity=home_key,
        recipient=worker_cert,
        spool=str(tmp_path / "sending"),
        objects=tickets(False),
    )
    worker = dict(
        shared,
        recordings=str(source),
        identity=worker_key,
        recipient=home_cert,
        spool=str(tmp_path / "reading"),
        objects=tickets(True),
    )

    # Check the environment inherited by an actual worker tool, not just the
    # parent's launch arguments. Forward the request to the real CMS binary.
    openssl = shutil.which("openssl")
    assert openssl
    tools = tmp_path / "tools"
    tools.mkdir()
    probe = tools / "openssl"
    probe.write_text(
        "#!/bin/sh\n"
        'test -z "${PGPASSWORD+x}${AWS_SESSION_TOKEN+x}${OTEL_EXPORTER_OTLP_HEADERS+x}${OMP_PRIVATE+x}" || exit 1\n'
        'test "$OTEL_SDK_DISABLED" = true || exit 1\n'
        'touch "${0%/*}/checked"\n'
        f'exec {shlex.quote(openssl)} "$@"\n'
    )
    probe.chmod(0o700)
    limits = {
        "OPENBLAS_NUM_THREADS": "1",
        "OMP_NUM_THREADS": "1",
        "MKL_NUM_THREADS": "1",
        "OMP_THREAD_LIMIT": "2",
        "VOLK_GENERIC": "1",
    }
    login_marker = secrets.token_hex(16)
    worker_env = {
        **limits,
        "PATH": str(tools) + os.pathsep + os.environ["PATH"],
        "PGPASSWORD": login_marker,
        "AWS_SESSION_TOKEN": "invented-session",
        "OTEL_EXPORTER_OTLP_HEADERS": "sample=invented-header",
        "OTEL_SDK_DISABLED": "false",
        "OMP_PRIVATE": "invented-nonstandard-control",
    }

    def run(action, cfg, *, fails=False):
        path = tmp_path / ("away-config" if action == "work" else "home-config")
        path.write_text(json.dumps(cfg))
        result = subprocess.run(
            [sys.executable, "-m", "airsweeper.harvest.remote", action, str(path)],
            env=worker_env if action == "work" else None,
            capture_output=True,
            check=False,
            timeout=45,
        )
        assert result.returncode == int(fails), result.stderr
        for token in (
            b"ticket=",
            login_marker.encode(),
            b"invented-session",
            b"invented-header",
            dsn.read_bytes(),
            Path(worker_key).read_bytes(),
            Path(home_key).read_bytes(),
        ):
            assert token not in result.stdout + result.stderr
        if not fails:
            return json.loads(result.stdout)
        assert b"failed" in result.stderr
        assert leases.counts(pg, key)["running"] == 1
        return None

    assert run("estimate", home)["input_parts"] == [2]
    assert not store and leases.counts(pg, key)["ready"] == 1
    # Lose a whole attempt. The ordinary claim path must be able to reclaim it.
    run("send", dict(home, spool=str(tmp_path / "lost")))
    pg.execute("UPDATE radio.harvest_job SET expires=clock_timestamp() WHERE plan=%s", (key,))
    interrupted.add(("PUT", "input-1"))
    run("send", home, fails=True)
    first = store["input-0"]
    worker.update(run("send", home))
    assert store["input-0"] == first
    assert run("send", home) == {"pin": worker["pin"]}
    source.rename(tmp_path / "offline")
    source.mkdir()
    run("work", dict(worker, deadline=1), fails=True)
    run("work", dict(worker, identity=home_key), fails=True)
    run("work", dict(worker, image="sha256:" + "b" * 64), fails=True)
    assert not any(source.iterdir())
    original = store["input-1"]
    store["input-1"] = original[:-1]
    run("work", worker, fails=True)
    store["input-1"] = original
    interrupted.add(("PUT", "output-1"))
    run("work", worker, fails=True)
    first = store["output-0"]
    assert run("work", worker) == {"sealed": True}
    assert (tools / "checked").is_file()
    assert store["output-0"] == first
    source.rename(tmp_path / "worker-copy")
    (tmp_path / "offline").rename(source)
    interrupted.add(("GET", "output-1"))
    run("collect", home, fails=True)
    interrupted.add(("GET", "output-0"))  # Already verified before the interruption.
    assert run("collect", home) == {"accepted": 1}
    assert run("collect", home) == {"accepted": 1}
    accepted = results / key / "1" / "2"
    arithmetic = json.loads((accepted / "manifest.json").read_bytes())["arithmetic"]
    assert {k: v for k, v in arithmetic.items() if v is not None} == limits, (
        "remote worker lost numerical controls"
    )
    assert bundles.audit_hash(accepted) == bundles.audit_hash(local)
    cluster.command([str(settings), "load"])
    assert leases.counts(pg, key)["loaded"] == 1
    # Inspect actual plaintext as well as wire bytes. Neither needs login material.
    for name, payload in store.items():
        identity = worker_key if name.startswith("input") else home_key
        plain = subprocess.run(
            ["openssl", "cms", "-decrypt", "-binary", "-inform", "DER", "-inkey", identity],
            input=payload,
            capture_output=True,
            check=True,
            timeout=10,
        ).stdout
        assert dsn.read_bytes() not in plain and b"PRIVATE KEY" not in plain
        if name == "progress":
            assert json.loads(plain) == {"phase": "sealed"}
    assert "progress" in store
    assert run("list", home) == {name: len(value) for name, value in store.items()}
    assert all(
        b"sigmf" not in value and b"PRIVATE KEY" not in value and dsn.read_bytes() not in value
        for value in store.values()
    )
    run("remove", home)
    assert not store
