"""Exercise the shared harvest guide with a fresh Docker Compose project and a killed worker."""

import json
import os
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path
from urllib.request import urlopen

HERE = Path(__file__).resolve().parent


def browse(address):
    """Follow a checked pager row from the viewer's message list into the item panel."""

    def fetch(path):
        with urlopen(f"http://{address}/api/v1/{path}", timeout=15) as response:
            return json.load(response)

    rows = fetch("messages?type=pocsag&check=passed")["items"]
    if len({row["recording"] for row in rows}) != 2:
        raise RuntimeError("the viewer did not show both recordings")
    row = rows[0]
    if row["type"] != "pocsag" or row["checked"] != "passed":
        raise RuntimeError("expected a checked pager message")
    item = fetch(f"items/{row['key']}?recording={row['recording']}")
    if (item["key"], item["recording"]) != (row["key"], row["recording"]):
        raise RuntimeError("viewer opened a different message")
    print("Viewer listed both recordings and opened a checked message.")


def exercise(root):
    project = "cluster-setup-" + uuid.uuid4().hex[:12]
    env = {k: v for k, v in os.environ.items() if not k.startswith("COMPOSE_")}
    for key in ("NODE_USER", "NODE_IMAGE"):
        env.pop(key, None)
    env["VIEWER_PORT"] = "0"

    def compose(*args, script=None, timeout=90):
        return subprocess.run(
            ["docker", "compose", "--project-name", project, *args],
            cwd=root,
            env=env,
            input=script,
            stdout=subprocess.PIPE,
            text=True,
            timeout=timeout,
            check=True,
        ).stdout.strip()

    def control(*args):
        return compose("run", "--rm", "-T", "one", "cluster", "/config/node.json", *args)

    run = ("run", "--rm", "-T")
    try:
        compose("up", "-d", "--wait", "db", timeout=180)
        compose(*run, "--entrypoint", "python", "prepare", "/example.py")
        build = (*run, "prepare", "cluster-plan", "/input/recordings")
        preview = compose(*build)
        compose(*build, "--output", "/input/jobs.jsonl")
        plan = root / "shared/input/jobs.jsonl"
        if plan.read_bytes() != (preview + "\n").encode() or len(preview.splitlines()) != 2:
            raise RuntimeError("expected the preview and the two-job plan to match")
        for node in ("one", "two"):
            compose(*run, node, "cluster-check", "/config/node.json")
        seeded = json.loads(control("seed"))
        if seeded.get("ready") != 2 or seeded["mode"] != "pause":
            raise RuntimeError("the two jobs were not seeded paused")

        # Hold the survivor so the first worker always owns ordinal one at the interruption.
        control("pause", "--node", "two")
        compose("up", "-d", "one", "two")
        victim = compose("ps", "-q", "one")
        control("resume", "--all")
        attempt = root / "one/spool" / seeded["plan"] / "1-1"
        deadline = time.monotonic() + 45
        while not (attempt / "result/harvest.db").is_file():
            if time.monotonic() >= deadline:
                raise TimeoutError("worker one did not start decoding")
            time.sleep(0.02)
        subprocess.run(
            ["docker", "kill", victim], check=True, timeout=15, stdout=subprocess.DEVNULL
        )
        interrupted = compose(
            "exec",
            "-T",
            "db",
            "psql",
            "-XqAt",
            "-U",
            "postgres",
            "-d",
            "harvest",
            "-c",
            """SELECT count(*) FROM radio.harvest_job WHERE ordinal=1 AND node='one'
                     AND state='running' AND attempt=1 AND digest IS NULL""",
        )
        if interrupted != "1":
            raise RuntimeError("worker one was not interrupted with an active job")
        print("Killed worker one during its first recording with the lease outstanding.")
        began = time.monotonic()
        control("resume", "--node", "two")
        compose("wait", "two", timeout=120)
        finished = json.loads(control("status"))
        if finished.get("done") != 2 or finished["errors"]:
            raise RuntimeError("the surviving worker did not complete the plan cleanly")
        print(f"Survivor completed both jobs in {time.monotonic() - began:.1f} seconds.")
        for action in ("verify", "load", "finalise", "indexes"):
            control(action)
        loaded = json.loads(control("status"))
        if loaded.get("loaded") != 2 or loaded["errors"]:
            raise RuntimeError("the search copy did not load both recordings cleanly")

        # The two generated passbands do not overlap. Local harvest selects covered channels.
        # Match recording.record's quiet-window audit policy. Work settings enter the hash.
        channels = [c for line in preview.splitlines() for c in json.loads(line)["channels"]]
        compose(
            *run,
            "prepare",
            "harvest",
            "--data",
            "/data/single",
            "--retain",
            "--audit",
            "0",
            *(flag for c in channels for flag in ("--channel", c)),
            "/input/recordings",
        )
        print(
            compose(
                *run,
                "--entrypoint",
                "python",
                "-v",
                "./prepare/single:/single:ro",
                "one",
                "-",
                script=(HERE / "cluster_audit.py").read_text(),
            )
        )
        compose(*run, "migrate")
        compose("up", "-d", "--wait", "viewer")
        browse(compose("port", "viewer", "8090"))
    finally:
        compose("--profile", "*", "down", "--volumes", "--timeout", "5")


def main(image):
    """Use only generated inputs, a random loopback port and disposable database files."""
    start = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="cluster-setup-") as temp:
        root = Path(temp) / "trial"
        subprocess.run(["just", "cluster-setup", str(root), image], check=True, timeout=30)
        exercise(root)
    print(f"Shared harvest walk-through passed in {time.monotonic() - start:.1f} seconds.")


if __name__ == "__main__":
    main(sys.argv[1])
