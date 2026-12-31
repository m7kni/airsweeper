"""Read finished SigMF pairs into a dedicated shared harvest search copy."""

import argparse
import fcntl
import json
import os
import sys
import tempfile
import time
from pathlib import Path

from airsweeper.sigmf import RecordingError, read_meta

from . import cluster, leases, planner, progress
from .leases import PlanError


def _seen(cfg, state, options):
    # One source owns a loaded recording, even after an upgrade. Include
    # recordings published by ordinary cluster commands before this service.
    with cluster.connect(cfg) as pg:
        seen = set()
        if pg.execute("SELECT to_regclass('radio.harvest_source')").fetchone()[0]:
            seen.update(
                path.removesuffix(".zst").removesuffix(".sigmf-data") + ".sigmf-meta"
                for (path,) in pg.execute("""SELECT r.path FROM radio.recording r
                    JOIN radio.harvest_source s ON s.recording_id=r.id""")
            )
    # A scan with no eligible channels has no job or replica source. Only
    # trust that negative result for this exact policy and reader release.
    for receipt in state.glob("complete-*.json"):
        batch = progress.read(receipt)
        if batch["release"] == cfg["release"] and batch["options"] == options:
            seen.update(batch["empty"])
    return seen


def _finished(source, seen, limit):
    # The producer publishes metadata last. Size or age alone never closes a recording.
    found = {}
    for path in sorted(source.rglob("*.sigmf-meta")):
        if str(path) in seen or path.is_symlink() or not path.is_file():
            continue
        meta = read_meta(path, allow_missing_data=True)
        data = path.parent / meta.file
        if meta.removed or not meta.samples or data.is_symlink() or not data.is_file():
            continue
        if data.name not in (
            path.with_suffix(".sigmf-data").name,
            path.with_suffix(".sigmf-data.zst").name,
        ):
            continue
        if not meta.frames and data.stat().st_size != meta.samples * meta.sample_bytes:
            continue
        found[path] = data
        if len(found) == limit:
            break
    return found


def _scan(inputs, state, options):
    # Give the planner only this snapshot, not previous batches or later arrivals.
    # Resolve the private view back to the original names before opening any samples.
    with tempfile.TemporaryDirectory(dir=state) as tmp:
        view = Path(tmp) / "input"
        view.mkdir()
        originals = {}
        for i, (path, data) in enumerate(inputs.items()):
            folder = view / str(i)
            folder.mkdir()
            alias = folder / path.name
            alias.symlink_to(path)
            (folder / data.name).symlink_to(data)
            originals[str(alias)] = str(path)
        output = Path(tmp) / "pending"
        if planner.main([str(view), "--output", str(output), "--defer-scan", *options]):
            raise PlanError("cannot plan batch")
        rows = [json.loads(line) for line in output.read_bytes().splitlines()]
        if {row["metadata"] for row in rows} != originals.keys():
            raise PlanError("planner omitted a recording; check the input format and rate")
        for row in rows:
            row["metadata"] = originals[row["metadata"]]
    entries = []
    for row in sorted(rows, key=lambda item: item["metadata"]):
        if entry := planner.discover(row):
            entries.append(entry)
    return entries


def _prepare(state, cfg, entries):
    raw = "".join(
        json.dumps(row, separators=(",", ":"), allow_nan=False) + "\n" for row in entries
    ).encode()
    key, _ = leases.parse_plan(raw, cfg["release"])
    folder = state / key
    folder.mkdir(exist_ok=True)
    plan = folder / "plan.jsonl"
    # Nothing can reach the queue until the active batch points at complete files.
    plan.write_bytes(raw)
    progress.write(folder / "node.json", cfg | {"plan": str(plan)})
    return key


def _process(state, key, cfg):
    node = state / key / "node.json"
    frozen = cluster.settings(node)
    plan, rows = leases.read_plan(Path(frozen["plan"]), cfg["release"])
    if plan != key or frozen != cfg | {"plan": str(node.parent / "plan.jsonl")}:
        raise PlanError("restore the original node settings and release to finish this batch")

    def act(*args):
        cluster.command([str(node), *args])

    # Seed is deliberately not an upsert. Check the queue itself after a crash,
    # including the interval between the seed commit and the first resume.
    with cluster.connect(cfg) as pg:
        exists = pg.execute("SELECT to_regclass('radio.harvest_plan')").fetchone()[0]
        if (
            not exists
            or not pg.execute("SELECT 1 FROM radio.harvest_plan WHERE plan=%s", (key,)).fetchone()
        ):
            act("seed")
        counts = leases.counts(pg, key)
        if counts.get("done", 0) != len(rows):
            if cfg.get("reference_plan"):
                act("reference-check")
            if not (node.parent / "started").exists():
                act("resume", "--all")
                progress.write(node.parent / "started", {"plan": key})
            if leases.mode_of(pg, key, cfg["node"]) != "resume":
                raise PlanError("queue held; check cluster status before resuming")
            act("run")
            counts = leases.counts(pg, key)
        if counts.get("done") != len(rows):
            failure = pg.execute(
                "SELECT ordinal,error FROM radio.harvest_job WHERE plan=%s AND state='error' ORDER BY ordinal LIMIT 1",
                (key,),
            ).fetchone()
            if failure:
                raise PlanError(
                    f"ordinal {failure[0]} failed ({failure[1]}); check status and retry"
                )
            raise PlanError("unfinished queue; check cluster status")
    act("verify")
    act("load")
    act("finalise")


def _pass(args):
    cfg = cluster.settings(args.settings)
    for name in ("spool", "results"):
        if Path(cfg[name]).resolve().is_relative_to(args.source):
            raise PlanError("keep spool and results outside the recording tree")
    state = args.state
    active = state / "active.json"
    batch: dict = progress.read(active)
    if not batch:
        inputs = _finished(args.source, _seen(cfg, state, args.options), args.limit)
        if not inputs:
            print("No new finished recordings.", flush=True)
            return
        entries = _scan(inputs, state, args.options)
        if any(not leases.capacity(row, {cfg["node"]: cfg}) for row in entries):
            raise PlanError("check the node memory and thread limits before seeding")
        plans = [_prepare(state, cfg, group) for group in (entries[:1], entries[1:]) if group]
        paths = list(map(str, inputs))
        batch.update(
            {
                "inputs": paths,
                "empty": sorted(set(paths) - {row["metadata"] for row in entries}),
                "release": cfg["release"],
                "options": args.options,
                "plans": plans,
                "next": 0,
            }
        )
        progress.write(active, batch)
    while batch["next"] < len(batch["plans"]):
        key = batch["plans"][batch["next"]]
        stage = "first result (rest held)" if not batch["next"] else "remaining recordings"
        print(f"{stage}: {key}", flush=True)
        _process(state, key, cfg)
        batch["next"] += 1
        progress.write(active, batch)
    active.rename(state / f"complete-{time.time_ns()}.json")
    print(f"Finished {len(batch['inputs'])} recordings.", flush=True)


def main(argv=None):
    """Run one bounded batch, or wait between successful passes."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("settings", type=Path, help="cluster node JSON template")
    parser.add_argument("source", type=Path, help="read-only finished recording tree")
    parser.add_argument("state", type=Path, help="persistent private batch directory")
    parser.add_argument("--interval", type=int, help="repeat after this many seconds")
    parser.add_argument("--limit", type=int, default=100, help="maximum recordings per batch")
    parser.add_argument("--reader", action="append", default=[])
    parser.add_argument("--channel", action="append", default=[])
    parser.add_argument("--detectors-only", action="store_true")
    args = parser.parse_args(argv)
    if args.limit < 1 or (args.interval is not None and args.interval < 1):
        parser.error("limit and interval must be positive")
    args.options = [f"--reader={name}" for name in args.reader] + [
        f"--channel={channel}" for channel in args.channel
    ]
    if args.detectors_only:
        args.options.append("--detectors-only")
    previous = os.umask(0o077)
    try:
        args.source = args.source.resolve(strict=True)
        args.state = args.state.resolve()
        if not args.source.is_dir() or args.state.is_relative_to(args.source):
            raise PlanError("use a recording directory with separate state outside it")
        args.state.mkdir(mode=0o700, parents=True, exist_ok=True)
        if args.state.stat().st_mode & 0o077:
            raise PlanError("use an owner-only state directory")
        with (args.state / "lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            while True:
                _pass(args)
                if args.interval is None:
                    return 0
                time.sleep(args.interval)
    except PlanError as error:
        print(f"Ingest stopped: {error}", file=sys.stderr)
    except RecordingError:
        print("Ingest stopped: check finished SigMF metadata and samples", file=sys.stderr)
    except Exception as error:  # noqa: BLE001 - driver and file errors can expose private rows or paths
        print(f"Ingest stopped: {type(error).__name__}", file=sys.stderr)
    finally:
        os.umask(previous)
    return 1


if __name__ == "__main__":
    sys.exit(main())
