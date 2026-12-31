"""Linux deadline guard for one remote job. Run as a separate, single-threaded process."""

import ctypes
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

PR_SET_CHILD_SUBREAPER = 36
CHILDREN = Path("/proc/thread-self/children")


def reap():
    """Each orphan becomes our child, even if the reader started a new session."""
    while True:
        try:
            if os.waitpid(-1, os.WNOHANG)[0]:
                continue
        except ChildProcessError:
            return
        # No other thread waits here. Each direct child's PID remains reserved
        # until we reap it. Repeat for any helpers adopted as these children die.
        children = CHILDREN.read_text().split()
        for child in children:
            pid = int(child)
            if os.waitid(os.P_PID, pid, os.WEXITED | os.WNOHANG | os.WNOWAIT) is None:
                os.kill(pid, signal.SIGKILL)
        if children:
            os.waitpid(-1, 0)


def run(deadline, path):
    # Unlike the live radio guard, never run with group-only cleanup. Do not
    # start a reader if the kernel cannot give us ownership of its descendants.
    if (
        sys.platform != "linux"
        or os.readlink("/proc/self") != str(os.getpid())
        or CHILDREN.read_text().strip()
    ):
        return 1
    if ctypes.CDLL(None).prctl(PR_SET_CHILD_SUBREAPER, 1, 0, 0, 0) != 0:
        return 1
    signal.signal(signal.SIGCHLD, signal.SIG_DFL)
    if time.time() >= deadline:
        return 1
    with subprocess.Popen(
        [
            sys.executable,
            "-I",
            "-c",
            (
                "import sys; from pathlib import Path; from airsweeper.harvest.remote import command; "
                "command('work', Path(sys.argv[1]), child=True)"
            ),
            path,
        ],
        start_new_session=True,
    ) as worker:
        try:
            return worker.wait(timeout=max(0, deadline - time.time()))
        except subprocess.TimeoutExpired:
            return 124
        finally:
            worker.kill()
            worker.wait()
            reap()


if __name__ == "__main__":
    sys.exit(run(int(sys.argv[1]), sys.argv[2]))
