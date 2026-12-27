"""The viewer between a browser and the live service. The radios are simulated."""

from __future__ import annotations

import http.client
import json
import socket
import threading
import time
from collections.abc import Generator, Iterator
from contextlib import closing, contextmanager, suppress
from pathlib import Path
from typing import Any

import pytest
import uvicorn

from airsweeper.config import load
from airsweeper.viewer import create_app
from airsweeper.viewer.settings import resolve
from tests.live.programs import Bench, Events, free_port
from tests.live.simulated import VOICE_HZ
from tests.live.waiting import until


@pytest.fixture
def bench(tmp_path: Path) -> Iterator[Bench]:
    made = Bench(tmp_path)
    try:
        yield made
    finally:
        made.end()


class Viewer:
    def __init__(self, port: int) -> None:
        self.port = port

    def ask(self, method: str, path: str, body: Any = None, **headers: str) -> tuple[int, Any]:
        with closing(http.client.HTTPConnection("127.0.0.1", self.port, timeout=40)) as link:
            sent = None
            if method == "POST":
                sent = json.dumps(body or {})
                origin = f"http://127.0.0.1:{self.port}"
                headers = {"Origin": origin, "Content-Type": "application/json", **headers}
            link.request(method, f"/api/v1/live{path}", sent, headers)
            reply = link.getresponse()
            raw = reply.read()
            assert b"made-up" not in raw, "a serial number stays on the radio computer"
            return reply.status, json.loads(raw)


@contextmanager
def viewer(root: Path, live: str) -> Generator[Viewer]:
    secret = root / "read.dsn"
    secret.write_text("host=127.0.0.1 port=1 user=example dbname=example")
    secret.chmod(0o600)
    path = root / "viewer.toml"
    path.write_text(f"[viewer]\nread_dsn_file = 'read.dsn'\nlive = '{live}'\n")
    port = free_port()
    app = create_app(resolve(load(path).viewer, root))
    server = uvicorn.Server(
        uvicorn.Config(app, port=port, log_level="warning", timeout_graceful_shutdown=1)
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    until(lambda: server.started, what="the start of the viewer")
    try:
        yield Viewer(port)
    finally:
        server.should_exit = True
        thread.join(20)


def test_everything_goes_through_the_viewer(bench: Bench) -> None:
    bench.start()
    with viewer(bench.root, f"http://127.0.0.1:{bench.port}") as page:
        code, found = page.ask("GET", "")
        assert (code, found["available"]) == (200, True)
        assert [radio["radio"] for radio in found["radios"]] == ["a", "b"]
        code, found = page.ask("POST", "/radios/a/tune", {"hz": VOICE_HZ, "mode": "nfm"})
        assert (code, found["state"]) == (200, "listening")
        with Events(page.port, "/api/v1/live/radios/a/events", {}) as events:
            until(lambda: events.of("spectrum"), what="a spectrum")
            code, found = page.ask("POST", "/radios/a/record", {"seconds": 3})
            assert code == 200
            name = found["recording"]["id"]
        # The browser is gone. The recording goes on.
        with closing(http.client.HTTPConnection("127.0.0.1", page.port, timeout=20)) as link:
            link.request("GET", "/api/v1/live/radios/a/sound")
            reply = link.getresponse()
            assert reply.getheader("Content-Type") == "audio/wav"
            assert reply.read(4) == b"RIFF"
            assert len(reply.read(20_000)) == 20_000
        code, found = page.ask("POST", "/radios/a/tune", {"hz": 2 * VOICE_HZ, "mode": "nfm"})
        assert (code, found["error"]["code"]) == (409, "refused")
        assert name in found["error"]["message"]
        assert bench.ended(name)["state"] == "complete"
        code, found = page.ask("GET", f"/recordings/{name}")
        assert found["recording"]["processing"] == [{"name": name, "state": "ready"}]
        code, found = page.ask("POST", f"/recordings/{name}/stop")
        assert (code, found["recording"]["id"]) == (200, name)
        assert page.ask("POST", "/radios/a/release")[1]["state"] == "free"


def test_a_closed_page_frees_the_radio_later(bench: Bench) -> None:
    bench.idle = 1
    bench.settings()
    bench.start()
    with viewer(bench.root, f"http://127.0.0.1:{bench.port}") as page:
        page.ask("POST", "/radios/a/tune", {"hz": VOICE_HZ, "mode": "nfm"})
        with Events(page.port, "/api/v1/live/radios/a/events", {}):
            time.sleep(2.5)
            assert bench.radio("a")["state"] == "listening"
        until(lambda: bench.radio("a")["state"] == "free", what="the release")


def test_the_viewer_works_without_the_service(bench: Bench) -> None:
    service = bench.start()
    with viewer(bench.root, f"http://127.0.0.1:{bench.port}") as page:
        page.ask("POST", "/radios/a/tune", {"hz": VOICE_HZ, "mode": "nfm"})
        with Events(page.port, "/api/v1/live/radios/a/events", {}) as events:
            until(lambda: events.of("spectrum"), what="a spectrum")
            service.kill()
            until(lambda: events.of("lost"), what="word of the lost link")
        code, found = page.ask("GET", "")
        assert (code, found["available"], found["radios"]) == (200, False, [])
        assert found["reason"] == "The radio computer cannot be reached."
        code, found = page.ask("POST", "/radios/a/tune", {"hz": VOICE_HZ, "mode": "nfm"})
        assert (code, found["error"]["code"], found["error"]["retry"]) == (503, "live_off", True)
        with closing(http.client.HTTPConnection("127.0.0.1", page.port, timeout=10)) as link:
            link.request("GET", "/healthz")
            assert link.getresponse().status == 200
        # and it comes back without a restart of the viewer
        bench.start()
        assert page.ask("GET", "")[1]["available"] is True
    with viewer(bench.root, "") as page:
        assert page.ask("GET", "")[1]["reason"] == "No live radio service is set up."


def test_names_and_other_sites_do_not_get_through(bench: Bench) -> None:
    bench.start()
    with viewer(bench.root, f"http://127.0.0.1:{bench.port}") as page:
        for name in ("a%2F..%2F..%2Fstatus", "a%3Fx", "a%20HTTP", "a%0d%0aX:1", "%C3%A9"):
            assert page.ask("POST", f"/radios/{name}/tune", {"hz": 1, "mode": "am"})[0] == 404
        body = {"hz": VOICE_HZ, "mode": "nfm"}
        assert page.ask("POST", "/radios/a/tune", body, Origin="http://other.example")[0] == 403
        assert bench.radio("a")["state"] == "free"


@pytest.mark.parametrize(
    "answer",
    [
        b"nonsense\r\n\r\n",
        b"HTTP/1.0 200 OK\r\nContent-Type: text/html\r\n\r\n<script>",
        b"HTTP/1.0 200 OK\r\nContent-Type: application/json\r\n\r\n[1]",
        b"HTTP/1.0 409 No\r\nContent-Type: application/json\r\n\r\n{}",
        b"",
        b"HTTP/1.0 200 OK\r\n" + b"x" * 40_000,
    ],
)
def test_an_answer_that_makes_no_sense(tmp_path: Path, answer: bytes) -> None:
    with (
        socket.create_server(("127.0.0.1", 0)) as server,
        viewer(tmp_path, f"http://127.0.0.1:{server.getsockname()[1]}") as page,
    ):

        def reply() -> None:
            for _ in range(2):
                link, _ = server.accept()
                with link:
                    link.recv(65_536)
                    link.sendall(answer)
                    link.shutdown(socket.SHUT_WR)
                    link.settimeout(2)
                    with suppress(OSError):
                        link.recv(1)

        thread = threading.Thread(target=reply, daemon=True)
        thread.start()
        assert page.ask("GET", "")[1]["available"] is False
        code, found = page.ask("GET", "/radios/a/sound")
        assert (code, found["error"]["code"]) == (503, "live_off")
        thread.join(10)
