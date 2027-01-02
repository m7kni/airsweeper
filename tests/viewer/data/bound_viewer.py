"""Run the viewer command on the browser check's inherited loopback socket."""

import os
import socket
import sys
from contextlib import ExitStack
from functools import partialmethod
from pathlib import Path
from unittest.mock import patch

import uvicorn

from airsweeper import cli

if __name__ == "__main__":
    with ExitStack() as stack:
        if path := os.environ.get("VIEWER_INVENTED_REGISTER"):
            from airsweeper import reference

            invented = reference.Register(Path(path).read_bytes())
            stack.enter_context(
                patch.object(
                    reference,
                    "_snapshot",
                    lambda tables: invented if tables.manifest.id == "uk" else None,
                )
            )
        with socket.socket(fileno=int(sys.argv[1])) as listener:
            listener.set_inheritable(False)
            # Supply Uvicorn's sockets argument without adding a test switch to the CLI.
            run = partialmethod(uvicorn.Server.run, sockets=[listener])
            with patch.object(uvicorn.Server, "run", run):
                sys.exit(cli.main(["viewer", *sys.argv[2:]]))
