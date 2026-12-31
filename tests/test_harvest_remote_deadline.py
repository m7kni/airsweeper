"""A decoder that starts a new session must not outlive remote work."""

import hashlib
import json
import os
import shlex
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest


@pytest.mark.skipif(sys.platform != "linux", reason="Linux worker process ownership")
def test_remote_deadline_stops_reader_session(tmp_path):
    class Index(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"invented")

    # At the first external tool boundary, run the actual decoder launcher.
    # The reader holds a socket until stopped. Closing our end releases it even
    # on a broken supervisor, without signalling any process by number.
    with socket.socket() as listener, HTTPServer(("127.0.0.1", 0), Index) as server:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        listener.settimeout(2)
        reader = tmp_path / "reader.py"
        reader.write_text(
            "import os, socket\n"
            "assert os.getsid(0) == os.getpid()\n"
            f"with socket.create_connection({listener.getsockname()!r}, timeout=30) as link:\n"
            "    link.sendall(b'ready')\n"
            "    link.recv(1)\n"
        )
        launcher = tmp_path / "launch.py"
        launcher.write_text(
            "import sys\nfrom airsweeper.listen.decoder import capture\n"
            f"capture([sys.executable, {str(reader)!r}], timeout=30, cwd={str(tmp_path)!r})\n"
        )
        tool = tmp_path / "openssl"
        tool.write_text("#!/bin/sh\nexec " + shlex.join([sys.executable, "-I", str(launcher)]))
        tool.chmod(0o700)
        deadline = int(time.time()) + 7
        cfg = tmp_path / "worker.json"
        cfg.write_text(
            json.dumps(
                {
                    "image": "sha256:" + "a" * 64,
                    "deadline": deadline,
                    "spool": str(tmp_path / "spool"),
                    "recordings": str(tmp_path),
                    "identity": "unused",
                    "pin": hashlib.sha256(b"invented").hexdigest(),
                    "objects": {
                        "input": {"GET": f"http://127.0.0.1:{server.server_port}/input?test"}
                    },
                }
            )
        )
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            result = subprocess.run(
                [sys.executable, "-m", "airsweeper.harvest.remote", "work", str(cfg)],
                env={"PATH": str(tmp_path) + os.pathsep + os.environ["PATH"]},
                capture_output=True,
                check=False,
                timeout=15,
            )
            assert result.returncode == 1, result.stderr
            assert time.time() >= deadline
            with listener.accept()[0] as link:
                link.settimeout(1)
                assert link.recv(5, socket.MSG_WAITALL) == b"ready"
                try:
                    assert link.recv(1) == b""
                except TimeoutError:
                    pytest.fail("reader session survived the remote deadline")
        finally:
            server.shutdown()
            thread.join(timeout=2)
