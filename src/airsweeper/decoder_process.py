"""Bound external decoder processes without importing the readers that use them."""

import math
import os
import subprocess
import sys
import time
from contextlib import suppress
from selectors import EVENT_READ, DefaultSelector
from signal import SIGKILL

# Set limits in a fresh interpreter, not a preexec_fn in a threaded worker.
_LAUNCH = """
import os, resource, sys

def bound(kind, maximum):
    soft, hard = resource.getrlimit(kind)
    cap = min(x for x in (soft, hard, maximum) if x != resource.RLIM_INFINITY)
    resource.setrlimit(kind, (cap, cap))

bound(resource.RLIMIT_CORE, 0)
bound(resource.RLIMIT_AS, int(sys.argv[2]) * 1024**3)
bound(resource.RLIMIT_CPU, int(sys.argv[1]))
os.execvp(sys.argv[3], sys.argv[3:])
"""


def launcher(command: list[str], cpu: float, *, memory_gib: int = 4) -> list[str]:
    """Apply a job's CPU and address space budgets before starting the requested tool."""
    return [
        sys.executable,
        "-I",
        "-S",
        "-c",
        _LAUNCH,
        str(math.ceil(cpu)),
        str(memory_gib),
        *command,
    ]


def stop_group(pid: int) -> None:
    """Stop the session leader and any helpers still holding the job's pipes."""
    with suppress(ProcessLookupError):
        os.killpg(pid, SIGKILL)


class OutputRejected(subprocess.SubprocessError):
    """A tool reported a known fatal error before it stopped."""


def _watch_output(child, command, timeout, marker):
    """Drain both pipes, stopping at a fatal marker without exposing its log line."""
    deadline = time.monotonic() + timeout
    stdout, stderr = bytearray(), bytearray()
    with DefaultSelector() as selector:
        selector.register(child.stdout, EVENT_READ, stdout)
        selector.register(child.stderr, EVENT_READ, stderr)
        while selector.get_map():
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not (ready := selector.select(remaining)):
                raise subprocess.TimeoutExpired(command, timeout)
            for key, _ in ready:
                part = os.read(key.fd, 65536)
                if not part:
                    selector.unregister(key.fd)
                    continue
                output = key.data
                start = max(0, len(output) - len(marker) + 1)
                output.extend(part)
                if output.find(marker, start) != -1:
                    raise OutputRejected
    child.wait(timeout=max(0, deadline - time.monotonic()))
    return bytes(stdout), bytes(stderr)


def execute(command, *, timeout, input, memory_gib=4, fatal_output=b"", **kwargs):
    """Start the tool in a bounded session and stop the group if it does not finish."""
    launch = launcher(command, timeout, memory_gib=memory_gib)
    with subprocess.Popen(launch, start_new_session=True, **kwargs) as child:
        try:
            if fatal_output:
                stdout, stderr = _watch_output(child, command, timeout, fatal_output)
            else:
                stdout, stderr = child.communicate(input, timeout=timeout)
        except subprocess.TimeoutExpired as error:
            raise subprocess.TimeoutExpired(command, timeout) from error
        finally:
            # Signal before the context manager reaps the leader, including on interruption.
            if child.returncode is None:
                stop_group(child.pid)
        if child.returncode:
            raise subprocess.CalledProcessError(child.returncode, command)
        return subprocess.CompletedProcess(command, child.returncode, stdout, stderr)
