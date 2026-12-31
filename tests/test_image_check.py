"""Run the parallel image check without a Docker daemon."""

import os
import shutil
import subprocess
from pathlib import Path

import pytest


@pytest.mark.parametrize(
    "failure", ["", "database", "demo", "probe", "stop", "volume", "tests", "viewer", "decoders"]
)
def test_image_check_launch(tmp_path: Path, failure: str) -> None:
    shutil.copyfile(Path(__file__).parents[1] / "justfile", tmp_path / "justfile")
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
    docker.write_text("""#!/bin/bash
case "$*" in
    'run --rm '*'synthetic:check demo --no-web --check') leg=demo ;;
    'run --rm '*'--entrypoint python synthetic:check /check_decoders.py') leg=decoders ;;
    'run --rm --user root '*'--entrypoint bash synthetic:check -ec '*'python -m pytest '*) leg=tests ;;
    *) exit 2 ;;
esac
if [[ $leg == tests ]]; then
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
        },
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    demo_failures = {"database", "demo", "probe", "stop", "volume"}
    expected = ["decoders", "tests"]
    if failure not in {"database", "demo", "probe"}:
        expected.append("demo")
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
    reached = steps[: steps.index(last.get(failure, "volumes")) + 1]
    assert trace.read_text().splitlines() == [*reached, "cleanup"]
    if failure == "volume":
        assert "Image demo left a volume behind." in run.stderr
