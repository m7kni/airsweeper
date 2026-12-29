"""Starts the programs under test and talks to them."""

from __future__ import annotations

import http.client
import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Self

from airsweeper.storage import Folder
from tests.live.simulated import RATE
from tests.live.waiting import until

ROOT = Path(__file__).parents[2]
SETTINGS = """[storage]
reserve_gb = {reserve}
[live]
port = {port}
labels = ["a", "b"]
warning_s = {warning}
idle_s = {idle}
longest_s = 30
[[radio]]
label = "a"
driver = "synthetic"
serial = "made-up-1"
gain = 0.0
[[radio]]
label = "b"
driver = "synthetic"
serial = "made-up-2"
gain = 0.0
[[pass]]
name = "plan"
ranges_mhz = [[100.0, 100.1]]
seconds = 1
"""


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def _read(path: Path) -> bytes:
    try:
        return path.read_bytes()
    except OSError:
        return b""


def alive(pid: int) -> bool:
    stat = _read(Path(f"/proc/{pid}/stat"))
    return bool(stat) and stat.rpartition(b")")[2].split()[0] not in (b"Z", b"X")


@dataclass
class Bench:
    root: Path
    port: int = 0
    reserve: float = 0
    warning: float = 3
    idle: float = 60
    env: dict[str, str] = field(default_factory=dict)
    programs: list[subprocess.Popen[str]] = field(default_factory=list)

    def __post_init__(self) -> None:
        for name in ("locks", "usb", "data", "plan"):
            (self.root / name).mkdir()
        self.env = {
            **os.environ,
            "AIRSWEEPER_LOCKS": str(self.root / "locks"),
            "SIMULATED": str(self.root / "usb"),
            "OPENBLAS_NUM_THREADS": "1",
            "OTEL_SDK_DISABLED": "true",
            **self.env,
        }
        # Keep the port until the child has inherited it. Otherwise another test
        # can answer our first status request while the service is importing.
        self._listener = socket.create_server(("127.0.0.1", self.port))
        self.port = self._listener.getsockname()[1]
        self.settings()

    def settings(self) -> None:
        text = SETTINGS.format(
            port=self.port, reserve=self.reserve, warning=self.warning, idle=self.idle
        )
        for name in ("data", "plan"):
            (self.root / name / "config.toml").write_text(text)

    @property
    def folder(self) -> Folder:
        return Folder(self.root / "data")

    @property
    def plan(self) -> Folder:
        return Folder(self.root / "plan")

    def fault(self, serial: str, kind: str = "") -> None:
        path = self.root / "usb" / f"{serial}.fault"
        path.write_text(kind) if kind else path.unlink()

    def program(
        self, *words: str, module: str = "tests.live.simulated", pass_fds: tuple[int, ...] = ()
    ) -> subprocess.Popen[str]:
        if words[0] == "live" and not pass_fds:
            self._listener.close()  # the unmodified CLI binds its own port
        process = subprocess.Popen(
            [sys.executable, "-m", module, *words],
            cwd=ROOT,
            pass_fds=pass_fds,
            env=self.env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        self.programs.append(process)
        return process

    def start(self) -> subprocess.Popen[str]:
        if self._listener.fileno() == -1:  # restart on the same address
            self._listener = socket.create_server(("127.0.0.1", self.port))
        with self._listener as listener:
            fd = listener.fileno()
            service = self.program("live", str(self.folder.root), str(fd), pass_fds=(fd,))
        self.ready(service)
        return service

    def ready(self, service: subprocess.Popen[str]) -> None:
        def answers() -> bool:
            assert service.poll() is None, service.stdout and service.stdout.read()
            try:
                return self.get("/status")[0] == 200
            except OSError:
                return False

        until(answers, 30, "the start of the service")

    def record(self, *words: str) -> subprocess.Popen[str]:
        return self.program("record", "--data", str(self.plan.root), "--radio", "a", *words)

    def claimed(self) -> float:
        """Wait for a plan to claim a radio and return the time. Starting its program does not count."""
        until(lambda: any((self.root / "locks").glob("*.plan-*")), what="the claim of the plan")
        return time.time()

    def planned(self) -> list[dict[str, Any]]:
        """The finished recordings of the plan."""
        paths = sorted(self.plan.recordings.glob("*.sigmf-meta"))
        return [json.loads(path.read_text()) for path in paths]

    def end(self) -> None:
        self._listener.close()
        for process in self.programs:
            if process.poll() is None:
                process.send_signal(signal.SIGCONT)
                process.kill()
            process.wait()
            if process.stdout:
                process.stdout.close()
        for path in (self.root / "usb").glob("*.child"):  # what a driver started and nobody stopped
            pid = int(path.read_text())
            if alive(pid):
                os.kill(pid, signal.SIGKILL)

    def radio_process(self) -> int:
        """The process that reads the one radio in live use."""
        [found] = [
            int(path.parent.name)
            for path in Path("/proc").glob("[0-9]*/cmdline")
            if _read(path).endswith(b"\0radio\0")
            and b"airsweeper.live.guard" not in _read(path)
            and f"SIMULATED={self.root / 'usb'}\0".encode() in _read(path.with_name("environ"))
        ]
        return found

    # the service

    def _ask(self, method: str, path: str, body: Any = None) -> tuple[int, dict[str, Any]]:
        with closing(http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)) as link:
            sent = None if body is None else json.dumps(body)
            link.request(method, f"/v1{path}", sent, {"X-Airsweeper-Viewer": "1"})
            reply = link.getresponse()
            return reply.status, json.loads(reply.read())

    def get(self, path: str) -> tuple[int, dict[str, Any]]:
        return self._ask("GET", path)

    def post(self, path: str, body: Any = None) -> tuple[int, dict[str, Any]]:
        return self._ask("POST", path, {} if body is None else body)

    def tune(self, radio: str, hz: int, mode: str = "nfm") -> dict[str, Any]:
        code, found = self.post(f"/radios/{radio}/tune", {"hz": hz, "mode": mode})
        assert code == 200, found
        return found

    def begin(self, radio: str, seconds: float) -> str:
        code, found = self.post(f"/radios/{radio}/record", {"seconds": seconds})
        assert code == 201, found
        return found["recording"]["id"]

    def recording(self, name: str) -> dict[str, Any]:
        code, found = self.get(f"/recordings/{name}")
        assert code == 200, found
        return found["recording"]

    def ended(self, name: str, seconds: float = 20) -> dict[str, Any]:
        state = "unknown"
        changed = previous = time.monotonic()
        longest = 0.0
        polls = 0

        def finished() -> bool:
            nonlocal state, changed, previous, longest, polls
            current = self.recording(name)["state"]
            now = time.monotonic()
            polls += 1
            longest = max(longest, now - previous)
            previous = now
            if current != state:
                state, changed = current, now
            return state not in ("running", "saving")

        try:
            until(finished, seconds, f"the end of {name}")
        except AssertionError as error:
            # Do not make another request: it could block or hide the state at the deadline.
            sizes = {}
            for suffix in ("sigmf-data", "0.live", "sigmf-meta"):
                try:
                    sizes[suffix] = (self.folder.recordings / f"{name}.{suffix}").stat().st_size
                except OSError:
                    sizes[suffix] = None
            error.add_note(
                f"state={state}, data_bytes={sizes['sigmf-data']}, live_bytes={sizes['0.live']}, "
                f"metadata_bytes={sizes['sigmf-meta']}, observed_for={previous - changed:.2f}s, "
                f"polls={polls}, longest_poll_interval={longest:.2f}s"
            )
            raise
        return self.recording(name)

    def radio(self, label: str) -> dict[str, Any]:
        return next(r for r in self.get("/status")[1]["radios"] if r["radio"] == label)

    def samples(self, name: str) -> int:
        path = self.folder.recordings / f"{name}.0.live"
        return path.stat().st_size // 4 if path.exists() else 0

    def recorded(self, name: str, seconds: float) -> None:
        until(lambda: self.samples(name) > seconds * RATE, what="recording")


@dataclass
class Events:
    """Reads a stream of events in the background."""

    port: int
    path: str
    headers: dict[str, str] = field(default_factory=lambda: {"X-Airsweeper-Viewer": "1"})
    seen: list[tuple[float, str, dict[str, Any]]] = field(default_factory=list)

    def __enter__(self) -> Self:
        self._link = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        self._link.request("GET", self.path, headers=self.headers)
        self._reply = self._link.getresponse()
        assert self._reply.status == 200
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()
        return self

    def _run(self) -> None:
        kind = ""
        try:
            for raw in self._lines():
                if raw.startswith("event: "):
                    kind = raw[7:]
                elif raw.startswith("data: "):
                    self.seen.append((time.time(), kind, json.loads(raw[6:])))
        except OSError, ValueError, AttributeError:
            return

    def _lines(self) -> Iterator[str]:
        while line := self._reply.readline():
            yield line.decode().rstrip("\n")

    def of(self, kind: str) -> list[tuple[float, dict[str, Any]]]:
        return [(at, data) for at, name, data in self.seen if name == kind]

    def __exit__(self, *_: object) -> None:
        with_socket = self._link.sock or getattr(self._reply.fp, "raw", None)
        try:
            if isinstance(with_socket, socket.socket):
                with_socket.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        self._link.close()
        self._thread.join(5)
        self._reply.close()
