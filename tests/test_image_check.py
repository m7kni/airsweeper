"""Run the parallel image check without a Docker daemon."""

import os
import shutil
import subprocess
from pathlib import Path

import pytest


@pytest.mark.parametrize(
    "failure",
    [
        "",
        "database",
        "demo",
        "probe",
        "deadline",
        "exited",
        "stop",
        "volume",
        "tests",
        "viewer",
        "decoders",
    ],
)
def test_image_check_launch(tmp_path: Path, failure: str) -> None:
    root = Path(__file__).parents[1]
    shutil.copyfile(root / "justfile", tmp_path / "justfile")
    selector = Path("src/airsweeper/viewer/database_image.py")
    (tmp_path / selector).parent.mkdir(parents=True)
    shutil.copyfile(root / selector, tmp_path / selector)
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    # A sibling starting at the same time can still hold a writable descriptor
    # at exec. Reject executable temporary recipes without racing the kernel.
    guard = tmp_path / "guard"
    guard.write_text("""
if [[ $0 == "$JUST_TEMPDIR"/* && -x $0 ]]; then
    echo 'executable temporary image recipe' >&2
    exit 26
fi
""")
    docker = tmp_path / "docker"
    trace = tmp_path / "demo-steps"
    viewer = tmp_path / "tools/viewer/image_smoke.sh"
    viewer.parent.mkdir(parents=True)
    # Exercise the actual probe with a synthetic clock and HTTP transport.
    (tmp_path / "probe.py").write_text("""
import io, json, os, sys, time, urllib.request
from urllib.error import URLError

elapsed = 0
def sleep(seconds):
    global elapsed
    elapsed += seconds
    assert elapsed <= 240

time.sleep = sleep
time.monotonic = lambda: elapsed
responses = {
    "api/v1/sweep": {"cells": [1], "snapshot": {"main": 1}},
    "api/v1/detectors": {"types": [{"label": "Bare carrier"}]},
    "api/v1/recordings": {"recordings": [{"receiver": "synthetic", "recording": "one"}]},
    "api/v1/recordings/one/spectrum": {"source": "stored"},
}

def request(self, url, timeout):
    path = url.removeprefix("http://127.0.0.1:8080/")
    if path == "readyz":
        if elapsed < 230 or os.environ["FAILURE"] == "deadline":
            raise URLError(ConnectionRefusedError("connection refused"))
        return io.StringIO("{}")
    assert elapsed >= 230
    return io.StringIO(json.dumps(responses.pop(path)))

urllib.request.OpenerDirector.open = request
exec(sys.stdin.read())
assert not responses
""")
    docker.write_text("""#!/bin/bash
step() { echo "$1" >>"$TRACE"; }
stage() { step "$1"; [[ $FAILURE != "$1" ]] || exit 1; }
case "$*" in
    'image inspect --format {{.Id}} paradedb/paradedb:18-v0.28.4')
        echo "$PINNED_DB"; exit ;;
    'run -d --pull never --network none --name airsweeper-image-demo-'*"-db -e POSTGRES_PASSWORD -e POSTGRES_DB=airsweeper_demo $PINNED_DB -c listen_addresses=127.0.0.1")
        [[ -n $POSTGRES_PASSWORD ]] || exit 2
        stage database; echo db-id; exit ;;
    'run -d --pull never --network container:db-id --name airsweeper-image-demo-'*'-viewer -e AIRSWEEPER_DEMO_SIDECAR synthetic:check demo --check')
        [[ -n $AIRSWEEPER_DEMO_SIDECAR && $AIRSWEEPER_DEMO_SIDECAR == "$POSTGRES_PASSWORD" ]] || exit 2
        stage demo; echo demo-id; exit ;;
    'inspect --format '*' db-id demo-id')
        step inspect; printf '%s\\n' db-volume demo-volume; exit ;;
    'exec -i demo-id python -')
        stage probe
        if [[ $FAILURE == exited ]]; then exit 137; fi
        exec python3 probe.py ;;
    'inspect --format '*' demo-id')
        if [[ $FAILURE == exited ]]; then echo 'exited 17'; else echo 'running 0'; fi
        exit ;;
    'stop --timeout 30 demo-id')
        step stop; exit ;;
    'wait demo-id')
        step wait
        if [[ $FAILURE == stop ]]; then echo 9; else echo 0; fi
        exit ;;
    'rm --volumes demo-id')
        step remove-demo; exit ;;
    'rm --force --volumes db-id')
        step remove-db; exit ;;
    'volume ls --quiet')
        step volumes
        echo unrelated-volume
        if [[ $FAILURE == volume ]]; then echo db-volume; fi
        exit 0 ;;
    'logs --tail 30 airsweeper-image-demo-'*'-viewer') exit 0 ;;
    'rm --force --volumes airsweeper-image-demo-'*'-viewer airsweeper-image-demo-'*'-db')
        step cleanup; exit ;;
    'run --rm '*'--entrypoint python synthetic:check /check_decoders.py') leg=decoders ;;
    'run --rm --user root '*'--entrypoint bash synthetic:check -ec '*'python -m pytest '*) leg=tests ;;
    *) exit 2 ;;
esac
if [[ $leg == tests ]]; then
    if [[ -z $FAILURE ]] && ! grep -qx cleanup "$TRACE"; then
        echo 'image tests competing with demo startup' >&2
        exit 5
    fi
    # The ordinary shards lack rtl_433 and can skip the channel-width check.
    [[ " $* " == *' tests/test_listen_sensors.py '* ]] || exit 4
fi
[[ " $* " == *' --network none '* && " $* " == *' --pull never '* ]] || {
    echo 'image tests allow network access or image pulls' >&2
    exit 3
}
echo "$leg"
[[ $FAILURE != "$leg" ]]
""")
    viewer.write_text("""#!/bin/bash
[[ $1 == synthetic:check ]] || exit 2
echo viewer
[[ $FAILURE != viewer ]]
""")
    docker.chmod(0o755)
    viewer.chmod(0o755)
    run = subprocess.run(
        ["just", "image-check", "synthetic:check"],
        cwd=tmp_path,
        env={
            "PATH": f"{tmp_path}:{os.environ['PATH']}",
            "HOME": str(tmp_path),
            "JUST_TEMPDIR": str(scripts),
            "BASH_ENV": str(guard),
            "FAILURE": failure,
            "TRACE": str(trace),
            # Classic Docker can expose a cached image by platform config ID only.
            "PINNED_DB": "sha256:8a0ee226bcad3617b9691d0a05f3b15845b586b035d7a712a281d4cb4306b709",
        },
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert "image tests competing with demo startup" not in run.stderr
    demo_failures = {"database", "demo", "probe", "deadline", "exited", "stop", "volume"}
    expected = ["decoders", "tests"]
    if failure not in {"database", "demo", "probe", "deadline", "exited"}:
        expected.append(
            "Image demo served sweep, detectors and invented recordings from PostgreSQL."
        )
    if failure not in demo_failures:
        expected.append("Image demo exited cleanly and removed both containers and their volumes.")
    if failure != "tests":
        expected.append("viewer")
    assert sorted(run.stdout.splitlines()) == sorted(expected), run.stderr
    assert (run.returncode != 0) == bool(failure), run.stderr
    steps = [
        "database",
        "demo",
        "inspect",
        "probe",
        "stop",
        "wait",
        "remove-demo",
        "remove-db",
        "volumes",
    ]
    last = {"database": "database", "demo": "demo", "probe": "probe", "stop": "wait"}
    last.update(deadline="probe", exited="probe")
    if failure == "deadline":
        assert "readyz" in run.stderr and "240" in run.stderr and "running" in run.stderr
    if failure == "exited":
        assert "exited 17" in run.stderr
    reached = steps[: steps.index(last.get(failure, "volumes")) + 1]
    assert trace.read_text().splitlines() == [*reached, "cleanup"]
    if failure == "volume":
        assert "Image demo left a volume behind." in run.stderr
