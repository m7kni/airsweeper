"""Isolation of the live processes used in the tests."""

import errno
import socket
from concurrent.futures import ThreadPoolExecutor

from tests.live.programs import Bench


def test_start_cannot_read_another_servers_reply(bench: Bench) -> None:
    """Try to take the chosen port before the service starts."""
    with socket.socket() as other:
        try:
            other.bind(("127.0.0.1", bench.port))
        except OSError as error:
            if error.errno != errno.EADDRINUSE:
                raise
            bench.start()
        else:
            # If the port was given up, hold an empty response open until the
            # readiness probe reads it. Propagate the result of the real start.
            other.listen()
            other.settimeout(5)
            with ThreadPoolExecutor(1) as pool:
                service = pool.submit(bench.start)
                peer, _ = other.accept()
                with peer:
                    peer.settimeout(5)
                    with peer.makefile("rb") as request:
                        assert request.readline().startswith(b"GET /v1/status ")
                    peer.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n")
                    service.result()
        assert bench.radio("a")["state"] == "free"
