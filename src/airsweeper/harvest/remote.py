"""Opt-in object relay for one fixed-plan recording per isolated worker.

Use python -m airsweeper.harvest.remote ACTION CONFIG. Keep each private JSON
config, spool and object prefix exclusive to one attempt. Never send node
settings to the worker. With a seeded, resumed queue, estimate then send at
home. Pass the printed pin to the worker out of band. Run work there, then
collect at home and use the normal cluster load command. Repeat the same
action to resume. List inspects the reserved objects; remove deletes only
those objects. An abandoned claim expires like any other cluster attempt.

Both configs: spool (absolute), image (sha256:...), identity (local ephemeral
RSA PEM key file), recipient (other end's trusted X.509 PEM certificate file),
objects (map from name to method to expiring HTTPS URL), azure (optional).
Give home PUT input and GET output, the worker GET input and PUT output and
progress. Include numbered parts input-0, output-0 etc. in transfer order,
reserving enough for results (32 MiB parts, rounded up per file). Give only
home HEAD and DELETE for every reserved object. Use separate
short-lived signed URLs per method, no account keys. Refresh URLs in place.

Home: settings (cluster node file), deadline (Unix seconds). Use a dedicated
node and a lease covering the deadline and collection. Linux worker: pin, deadline
(no later than home's), recordings (empty isolated mount at the same absolute
path as the original directory). Run as an unprivileged user in the pinned
image with only object storage reachable. Both ends need OpenSSL 3 or later.
Use private directories and fresh keys. The worker and its software must be
trusted with plaintext and results. The image digest is a deployment input,
not attestation. Keep the input immutable. Only send authorised recordings.
For signed URLs use e.g. objects = {"input": {"GET": "..."}, ...} on the
worker. The progress object carries the latest encrypted reading/sealed phase.
Store and transfer estimates exclude encryption overhead and assume a result
as large as the input or 32 MiB, whichever is larger.
"""

import argparse
import fcntl
import json
import os
import re
import secrets
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from airsweeper.sigmf import read_meta

from . import bundles, cluster, leases, progress, recording
from .remote_store import PART, cms, receive, request, require, send


def pair(entry):
    source = Path(entry["metadata"])
    data = source.with_name(read_meta(source, sequential=True).file)
    require(
        source.name.endswith(".sigmf-meta")
        and data.name.endswith((".sigmf-data", ".sigmf-data.zst"))
    )
    require(not source.is_symlink() and not data.is_symlink())
    return {source.name: source, data.name: data}


def estimate(entries):
    sizes = [[p.stat().st_size for p in pair(entry).values()] for entry in entries]
    # Allow one result budget equal to the input or at least one part per job.
    storage = sum(sum(row) + max(PART, sum(row)) for row in sizes)
    return {
        "input_parts": [sum((n + PART - 1) // PART for n in row) for row in sizes],
        "estimated_store_bytes": storage,
        "estimated_transfer_bytes": 2 * storage,
    }


def home(action, cfg, spool):
    node = cluster.settings(Path(cfg["settings"]))
    plan, entries = leases.read_plan(Path(node["plan"]), node["release"])
    if action == "estimate":
        return estimate(entries)
    path = spool / "claim.json"
    job: dict = progress.read(path)
    if action == "send" and not job:
        require(time.time() < cfg["deadline"] < time.time() + node["lease_seconds"])
        with cluster.connect(node) as pg:
            lease = leases.claim(pg, plan, node, [])
        require(lease is not None)
        entry = entries[lease.ordinal - 1]
        job = {
            "plan": plan,
            "node": node["node"],
            "ordinal": lease.ordinal,
            "attempt": lease.attempt,
            "release": node["release"],
            "image": cfg["image"],
            "deadline": cfg["deadline"],
            "target": str(Path(node["results"]) / plan / str(lease.ordinal) / str(lease.attempt)),
            "challenge": secrets.token_hex(32),
            "entry": {
                k: entry[k]
                for k in (
                    "metadata",
                    "channels",
                    "timing",
                    "parent_start",
                    "sensor_workers",
                    "memory_mib",
                )
                if k in entry
            },
        }
        progress.write(path, job)
    require(job["plan"] == plan and job["node"] == node["node"] and job["image"] == cfg["image"])
    ordinal, attempt = job["ordinal"], job["attempt"]
    target = Path(node["results"]) / plan / str(ordinal) / str(attempt)
    require(str(target) == job["target"])
    if action == "send":
        require(time.time() < job["deadline"])
        return {"pin": send(cfg, "input", job, pair(job["entry"]))}

    def verify(details, names):
        require(secrets.compare_digest(details["challenge"], job["challenge"]))
        require({"harvest.db", "manifest.json"} <= names)
        for name in names - {"harvest.db", "manifest.json"}:
            require(
                name.startswith(("audio/", "marks/", "checks/")) and ".." not in Path(name).parts
            )

    incoming = spool / "incoming"
    incoming.mkdir(mode=0o700, exist_ok=True)
    result = receive(cfg, "output", verify, incoming)
    bundles.verify(incoming, result["digest"])
    with bundles.immutable(incoming / "harvest.db") as db:
        require(
            db.execute("SELECT path FROM indexed_input").fetchall() == [(job["entry"]["metadata"],)]
        )
    digest = bundles.publish(incoming, target, node["result_floor_bytes"])
    with cluster.connect(node) as pg:
        require(leases.recover(pg, plan, node["node"], ordinal, attempt, digest))
    return {"accepted": ordinal}


def work(cfg, spool):
    root = Path(cfg["recordings"])
    require(root.is_absolute() and root.resolve() == root and root.is_dir())

    def verify(job, names):
        source = Path(job["entry"]["metadata"])
        require(source.parent == root and source.name in names and len(names) == 2)
        require(all(Path(n).name == n and n not in {".", ".."} for n in names))
        require(job["image"] == cfg["image"] and time.time() < cfg["deadline"] <= job["deadline"])
        marker = spool / "pin.json"
        if not marker.exists():
            require(not any(root.iterdir()))
            progress.write(marker, {"pin": cfg["pin"]})
        require(progress.read(marker)["pin"] == cfg["pin"])

    job = receive(cfg, "input", verify, root)
    entry = job["entry"]
    pair(entry)
    result = spool / "sealed"
    if not result.exists():
        request(cfg, "PUT", "progress", cms(cfg, b'{"phase":"reading"}'))
        require(time.time() < cfg["deadline"])
        with tempfile.TemporaryDirectory(dir=spool) as temp:
            folder = Path(temp) / "result"
            progress.write(folder.parent / "input.jsonl", entry)
            settings = {"release": job["release"], "node": job["node"], "copy_slots": 1}
            with recording.prepare(settings, entry, folder):
                recording.record(
                    settings, entry, folder, Path(job["target"]), journal=spool / "journal"
                )
            folder.rename(result)
    request(cfg, "PUT", "progress", cms(cfg, b'{"phase":"sealed"}'))
    digest = bundles.sha(result / "manifest.json")
    bundles.verify(result, digest)
    files = {
        str(path.relative_to(result)): path
        for path in (*bundles.files(result), result / "manifest.json")
    }
    send(cfg, "output", {"challenge": job["challenge"], "digest": digest}, files)
    return {"sealed": True}


def supervise(path, deadline):
    """Bound transfers and decoder descendants, not just the time between parts."""
    remaining = deadline - time.time()
    require(remaining > 0)
    # Only the dedicated guard adopts or signals children, never this caller.
    guard = Path(__file__).with_name("remote_guard.py")
    result = subprocess.run(
        [sys.executable, "-I", "-S", str(guard), str(deadline), str(path)],
        # The guard passes this environment straight to the worker. Apply the
        # manifest's allowlist before NumPy or any reader imports its runtime.
        env={
            **{name: value for name, value in bundles.arithmetic().items() if value is not None},
            "PATH": os.environ["PATH"],
            "OTEL_SDK_DISABLED": "true",
        },
        start_new_session=True,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )
    if result.returncode == 124:
        raise subprocess.TimeoutExpired("work", remaining)
    require(result.returncode == 0)
    return {"sealed": True}


def command(action, path, *, child=False):
    cfg = progress.read(path)
    if action in {"list", "remove"}:
        names = [
            name
            for name in cfg["objects"]
            if re.fullmatch(r"(?:input|output)(?:-\d+)?|progress", name)
        ]
        if action == "remove":
            for name in names:
                request(cfg, "DELETE", name)
            return {"removed": len(names)}
        return {name: n for name in names if (n := request(cfg, "HEAD", name)) is not None}
    require(re.fullmatch("sha256:[a-f0-9]{64}", cfg["image"]))
    if action == "work" and not child:
        require(type(cfg["deadline"]) is int)
        return supervise(path, cfg["deadline"])
    spool = Path(cfg["spool"])
    require(spool.is_absolute())
    spool.mkdir(mode=0o700, exist_ok=True)
    require(not spool.stat().st_mode & 0o077)
    with (spool / "lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return work(cfg, spool) if action == "work" else home(action, cfg, spool)


def main():
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("action", choices=("estimate", "send", "work", "collect", "list", "remove"))
    parser.add_argument("config", type=Path)
    args = parser.parse_args()
    try:
        print(json.dumps(command(args.action, args.config)))
    except Exception as error:  # noqa: BLE001 - credentials and private paths can occur in any error
        print(f"remote {args.action} failed: {type(error).__name__}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
