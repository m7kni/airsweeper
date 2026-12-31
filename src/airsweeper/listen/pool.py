"""An optional warm DSD-FME parent per busy channel thread, shared across recordings."""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path

from airsweeper import diagnostics
from airsweeper.decoder_programs import HARVEST_POOL_VARIABLE, command_for
from airsweeper.listen.decoder import Dsd, run


class _Worker:
    def __init__(self, path: Path):
        self.path = path
        self.started = False
        self.process: subprocess.Popen | None = None
        self.channel: socket.socket | None = None

    def start(self) -> socket.socket:
        client, server = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        try:
            with server:
                self.process = subprocess.Popen(
                    [self.path],
                    env=diagnostics.decoder_env(vocoder=True),
                    stdin=server.fileno(),
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
        except OSError:
            client.close()
            raise
        self.channel = client
        return client

    def close(self) -> None:
        if self.channel:
            self.channel.close()
            self.channel = None
        if self.process:
            self.process.kill()
            self.process.wait()
            self.process = None

    def execute(self, command: list[str], folder: Path, seconds: float) -> None:
        # One packet carries the exact same arguments as the standalone reader.
        # The descriptor gives the child its private working directory.
        packet = b"\0".join(map(os.fsencode, command)) + b"\0"
        began = time.monotonic()
        restart = self.channel is None and self.started
        try:
            channel = self.channel or self.start()
            self.started = True
            channel.settimeout(max(30, seconds * 4))
            fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
            try:
                if socket.send_fds(channel, [packet], [fd]) != len(packet):
                    raise OSError("short decoder request")
            finally:
                os.close(fd)
            reply = channel.recv(1)
            if not reply:
                raise OSError("decoder disconnected")
        except OSError as error:
            diagnostics.pooled(time.monotonic() - began, None, False)
            self.close()  # No stale reply can be mistaken for the next job.
            reason = "timed out" if isinstance(error, TimeoutError) else "unavailable"
            raise ValueError(f"decoder pool {reason}") from error
        diagnostics.pooled(time.monotonic() - began, reply[0], restart)
        if reply[0]:
            raise ValueError(f"{command[0]} exited with status {reply[0]}")


class _Pool(Dsd):
    def __init__(self, path: Path, forward_program: bool):
        self.path = path
        self.forward_program = forward_program
        self.local = threading.local()
        self.workers: list[_Worker] = []
        self.lock = threading.Lock()

    def execute(self, command: list[str], folder: Path, seconds: float) -> None:
        # A resident pool uses its linked decoder, not a selected external build.
        if command_for(command) != command:
            run(command, folder, seconds)
            return
        if not hasattr(self.local, "worker"):
            self.local.worker = _Worker(self.path)
            with self.lock:
                self.workers.append(self.local.worker)
        # Older listen launchers require the original fixed wire name.
        if not self.forward_program:
            command = ["dsd-fme", *command[1:]]
        self.local.worker.execute(command, folder, seconds)


@contextmanager
def decoder_pool(path: Path | None, *, forward_program: bool = False) -> Generator[Dsd | None]:
    """Join callers before exit. Forwarding the reader name requires a current launcher."""
    if path is None:
        yield None
        return
    option = HARVEST_POOL_VARIABLE if forward_program else "--decoder-pool"
    if not sys.platform.startswith("linux"):
        raise ValueError(f"{option} requires Linux")
    path = path.resolve()
    if not path.is_file() or not os.access(path, os.X_OK):
        raise ValueError(f"{option} needs an executable file")
    pool = _Pool(path, forward_program)
    try:
        yield pool
    finally:
        for worker in pool.workers:
            worker.close()
