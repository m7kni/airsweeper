"""Run the viewer command on the browser check's inherited loopback socket."""

import socket
import sys
from functools import partialmethod
from unittest.mock import patch

import uvicorn

from airsweeper import cli

if __name__ == "__main__":
    with socket.socket(fileno=int(sys.argv[1])) as listener:
        listener.set_inheritable(False)
        # Supply Uvicorn's sockets argument without adding a test switch to the CLI.
        run = partialmethod(uvicorn.Server.run, sockets=[listener])
        with patch.object(uvicorn.Server, "run", run):
            sys.exit(cli.main(["viewer", *sys.argv[2:]]))
