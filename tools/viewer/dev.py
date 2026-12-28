"""Run the real viewer and live service with a throwaway database and no devices."""

from __future__ import annotations

import argparse
import os
import signal
import socket
import subprocess
import sys
import tempfile
import time
from collections.abc import Generator
from contextlib import closing, contextmanager
from http.client import HTTPConnection
from pathlib import Path
from threading import Event

from tests.viewer import data
from tests.viewer.data import servers
from tools.viewer import dev_smoke

HOST = "127.0.0.1"
DOCKER = "/var/run/docker.sock"
RADIO = "EX-dev"
SETTINGS = """\
[storage]
reserve_gb = 0.25

[live]
listen = "{host}"
port = {live}
labels = ["{radio}"]
longest_s = 10

[[radio]]
label = "{radio}"
driver = "synthetic"
serial = "example-dev"
# The sweep demo uses a wide slice. Live use needs the first samples sooner.
rate_hz = 256000

[viewer]
listen = "{host}"
port = {viewer}
read_dsn_file = "read.dsn"
edit_dsn_file = "edit.dsn"
copies = "copies"
live = "http://{host}:{live}"
"""


def isolate(folder: Path) -> None:
    """Do not inherit a radio lock, database, remote daemon or telemetry destination."""
    for key in list(os.environ):
        if key.startswith(("AIRSWEEPER_", "DOCKER_", "OTEL_", "PG", "UVICORN_")):
            del os.environ[key]
    os.environ.update(
        DOCKER_HOST=f"unix://{DOCKER}",
        DOCKER_CONFIG=str(folder / "docker"),
        PGPASSFILE=str(folder / "no-password-file"),
        PGSERVICEFILE=str(folder / "no-service-file"),
        AIRSWEEPER_LOCKS=str(folder / "locks"),
        OTEL_SDK_DISABLED="true",
        OPENBLAS_NUM_THREADS="1",
    )


def socket_for() -> socket.socket:
    return socket.create_server((HOST, 0))


def write_dsn(path: Path, dsn: str) -> None:
    path.touch(mode=0o600, exist_ok=False)
    path.write_text(dsn)


def command(folder: Path, name: str, *actions: str) -> list[str]:
    return [
        sys.executable, "-I", "-m", "airsweeper.cli", name, *actions,
        "--data", str(folder / "data"), "--config", str(folder / "dev.toml"),
    ]  # fmt: skip


def environment(folder: Path) -> dict[str, str]:
    return os.environ | {"HOME": str(folder), "XDG_CONFIG_HOME": str(folder), "TMPDIR": str(folder)}


def check_running(process: subprocess.Popen, name: str) -> None:
    if (code := process.poll()) is not None:
        raise RuntimeError(f"airsweeper {name} exited with status {code}")


@contextmanager
def service(folder: Path, name: str) -> Generator[subprocess.Popen]:
    with subprocess.Popen(
        command(folder, name),
        cwd=folder,
        env=environment(folder),
        stdin=subprocess.DEVNULL,
        start_new_session=True,
    ) as process:
        try:
            yield process
        finally:
            process.terminate()
            try:
                process.wait(12)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGKILL)
                process.wait(5)


def ready(
    process: subprocess.Popen,
    name: str,
    port: int,
    path: str,
    stop: Event,
    headers: dict[str, str] | None = None,
) -> None:
    end = time.monotonic() + 45
    while not stop.is_set():
        check_running(process, name)
        try:
            with closing(HTTPConnection(HOST, port, timeout=2)) as link:
                link.request("GET", path, headers=headers or {})
                if link.getresponse().status == 200:
                    check_running(process, name)
                    return
        except OSError:
            pass
        if time.monotonic() >= end:
            raise RuntimeError(f"airsweeper {name} did not become ready")
        stop.wait(0.2)


def run(folder: Path, smoke: bool, stop: Event) -> None:
    if not Path(DOCKER).is_socket():
        raise RuntimeError(f"start a local Docker daemon at {DOCKER}")
    isolate(folder)
    with servers.paradedb() as (container, dsn):
        volumes = dev_smoke.volumes(container) if smoke else set()
        if stop.is_set():
            return
        (folder / "copies").mkdir(mode=0o700)
        print("Loading the invented evening into a fresh database.", flush=True)
        with servers.connect(dsn) as pg:
            data.fill(pg, folder)
            read = servers.reader(pg, dsn)
        write_dsn(folder / "read.dsn", read)
        write_dsn(folder / "edit.dsn", dsn)
        with socket_for() as live, socket_for() as viewer:
            ports = {"live": live.getsockname()[1], "viewer": viewer.getsockname()[1]}
        config = folder / "dev.toml"
        config.write_text(SETTINGS.format(host=HOST, radio=RADIO, **ports))
        subprocess.run(
            command(folder, "viewer", "migrate"),
            cwd=folder,
            env=environment(folder),
            stdin=subprocess.DEVNULL,
            check=True,
            timeout=60,
            stdout=subprocess.DEVNULL,
        )
        if stop.is_set():
            return
        with service(folder, "live") as live, service(folder, "viewer") as viewer:
            ready(live, "live", ports["live"], "/v1/status", stop, {"X-Airsweeper-Viewer": "1"})
            ready(viewer, "viewer", ports["viewer"], "/readyz", stop)
            if stop.is_set():
                return
            print(f"Synthetic viewer ready at http://{HOST}:{ports['viewer']}/", flush=True)
            if smoke:
                dev_smoke.exercise(ports["viewer"], RADIO)
            else:
                print("Press Ctrl+C to stop and discard all data.", flush=True)
                while not stop.wait(0.5):
                    check_running(live, "live")
                    check_running(viewer, "viewer")
    if smoke:
        dev_smoke.removed(container, volumes)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--smoke", action="store_true", help="check the viewer and exit")
    options = parser.parse_args()
    stop = Event()
    for number in (signal.SIGINT, signal.SIGTERM):
        # Let Docker return its container ID before leaving the context that owns it.
        signal.signal(number, lambda *_: stop.set())
    try:
        with tempfile.TemporaryDirectory(prefix="viewer-dev-") as place:
            run(Path(place).resolve(), options.smoke, stop)
    except (OSError, RuntimeError, subprocess.SubprocessError) as error:
        print(f"viewer-dev: {error}", file=sys.stderr)
        return 1
    return 1 if options.smoke and stop.is_set() else 0


if __name__ == "__main__":
    sys.exit(main())
