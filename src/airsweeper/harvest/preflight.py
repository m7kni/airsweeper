"""Check a shared harvest node before seeding. No probes write files or change the queue."""

import argparse
import math
import os
import shutil
import sys
import time
from pathlib import Path

from airsweeper import decoder_programs, listen_search
from airsweeper.sigmf import RecordingError, read_meta

from . import cluster, leases, parse, readers


def _database(cfg, problems):
    try:
        if not listen_search.private(Path(cfg["dsn_file"])):
            raise ValueError
    except OSError, ValueError:
        problems.append("Provide a non-empty dsn_file owned by this user with mode 0600.")
        return
    try:
        import psycopg
    except ImportError:
        problems.append("Install the search extra with airsweeper[search] to reach PostgreSQL.")
        return
    try:
        with cluster.connect(cfg) as pg, pg.transaction():
            pg.execute("SET TRANSACTION READ ONLY")
            pg.execute("SET LOCAL statement_timeout = '5s'")
            before = time.time()
            clock, replica, readonly, usage, create, temp = pg.execute("""
                SELECT extract(epoch FROM clock_timestamp())::float8, pg_is_in_recovery(),
                    current_setting('default_transaction_read_only')::boolean,
                    has_schema_privilege(to_regnamespace('radio'), 'USAGE'),
                    has_schema_privilege(to_regnamespace('radio'), 'CREATE'),
                    has_database_privilege(current_database(), 'TEMP')
            """).fetchone()
            if not before - 2 <= clock <= time.time() + 2:
                problems.append(
                    "Clocks differ by over two seconds. Synchronise this node and PostgreSQL."
                )
            if replica or readonly:
                problems.append("Database is read-only. Point dsn_file at a writable primary.")
            if usage is None:
                problems.append("Create a dedicated radio schema owned by the harvest writer.")
            elif not usage or not create:
                problems.append("Grant the writer USAGE and CREATE on the radio schema.")
            if not temp:
                problems.append("Grant the writer TEMP on this database.")
            installed = {row[0] for row in pg.execute("SELECT extname FROM pg_extension")}
            for name in ("pg_search", "postgis", "vector"):
                if name not in installed:
                    problems.append(f"Ask the database owner to run CREATE EXTENSION {name}.")
    except psycopg.Error, OSError, ValueError:
        problems.append(
            "Cannot check PostgreSQL. Check dsn_file, network, login and server access."
        )


def _storage(cfg, problems):
    spool, results = Path(cfg["spool"]), Path(cfg["results"])
    for label, folder, floor in (
        ("spool", spool, cfg["floor_bytes"] + cfg.get("reserve_bytes", 0)),
        ("results", results, cfg["result_floor_bytes"]),
    ):
        try:
            if not folder.is_dir() or not os.access(folder, os.R_OK | os.W_OK | os.X_OK):
                problems.append(
                    f"Create or mount {label} and grant this user read, write and search access."
                )
                continue
            if label == "spool" and folder.stat().st_mode & 0o077:
                problems.append("Keep the local spool private. Set mode 0700.")
            if shutil.disk_usage(folder).free <= floor:
                problems.append(
                    f"Free space in {label} until more than {floor} bytes are available."
                )
        except OSError:
            problems.append(f"Cannot inspect {label}. Check its mount and permissions.")
    try:
        local, shared = spool.resolve(), results.resolve()
        if local.is_relative_to(shared) or shared.is_relative_to(local):
            problems.append("Keep spool and results separate. Choose a private local spool.")
        if "share_id" in cfg:
            marker = results / ".airsweeper-share"
            if not cfg["share_id"] or marker.read_text().strip() != cfg["share_id"]:
                raise ValueError
    except OSError, ValueError:
        problems.append(
            "Cannot confirm the shared folder. Mount the matching results share and check share_id."
        )


def _recordings(cfg, rows, problems):
    local = {cfg["node"]: cfg}
    nodes = cfg.get("nodes", local)
    names = set()
    scanning = False
    for ordinal, row in enumerate(rows, 1):
        try:
            policy = row.get("discovery")
            channels = policy["channels"] if policy is not None else row["channels"]
            if not isinstance(channels, list) or type(row.get("sensor_workers", 1)) is not int:
                raise ValueError
            for key in ("cost", "seconds"):
                amount = row.get(key, 0)
                if type(amount) not in (int, float) or not math.isfinite(amount) or amount < 0:
                    raise ValueError
            requests = parse(channels)
            if not leases.capacity(row, nodes):
                problems.append(
                    f"Job {ordinal} fits no node. Check nodes, memory, threads and only_node."
                )
                continue
            if not leases.capacity(row, local):
                continue
            names.update(request.decoder for request in requests)
            if policy is not None:
                scanning = True
                names.update(policy["readers"])
                if cfg.get("input"):
                    continue
            path = Path(row["metadata"])
            meta = read_meta(path, sequential=True)
            samples = path.parent / meta.file
            if meta.removed or not samples.is_file() or not os.access(samples, os.R_OK):
                raise RecordingError
            size = samples.stat().st_size
            if not size or (samples.suffix != ".zst" and size != meta.samples * meta.sample_bytes):
                raise RecordingError
            if meta.rate_hz % 1000 or meta.rate_hz > 50_000_000:
                problems.append(
                    f"Job {ordinal} needs a whole number of kS/s up to 50 MS/s. Resample first."
                )
            if policy is None and not all(request.tuning.covered(meta) for request in requests):
                problems.append(
                    f"Job {ordinal} has uncovered channels. Check the centre and width."
                )
        except OSError, RecordingError:
            problems.append(
                f"Job {ordinal} cannot read input. Mount the complete recording at its plan path."
            )
        except ValueError, TypeError, KeyError, AttributeError, IndexError, OverflowError:
            problems.append(
                f"Invalid job {ordinal}. Check channels, estimates and node capacities."
            )
    if not names and not scanning:
        problems.append("No jobs fit this node. Check its label, memory and thread limits.")
    # The actual child receives these overrides before resolving its executables.
    env = cfg.get("env", {})
    if not isinstance(env, dict) or any(
        not isinstance(v, str) or "\0" in v or not k or "=" in k or "\0" in k
        for k, v in env.items()
    ):
        problems.append("Correct env in node settings. Use environment names and string values.")
        return
    keys = env.keys() & decoder_programs.lookup_variables()
    previous = {key: os.environ.get(key) for key in keys}
    try:
        os.environ.update({key: env[key] for key in keys})
        tools = list(readers.tools(names))
    finally:
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
    for reader, program, installed in tools:
        if not installed:
            problems.append(
                f"{reader} needs {program}. Install it on this node or remove that reader."
            )


def main(argv) -> int:
    """Report all independent problems without printing settings or database errors."""
    parser = argparse.ArgumentParser(prog="airsweeper cluster-check", description=__doc__)
    parser.add_argument("settings", type=Path, help="private node JSON file")
    args = parser.parse_args(argv)
    try:
        listen_search.private(args.settings)
        cfg = cluster.settings(args.settings)
    except leases.PlanError as error:
        print(f"Correct the settings file: {error}.", file=sys.stderr)
        return 1
    except OSError, ValueError:
        print(
            "Provide valid node JSON in a file owned by this user with mode 0600.", file=sys.stderr
        )
        return 1
    problems = []
    _storage(cfg, problems)
    try:
        plan, rows = leases.read_plan(Path(cfg["plan"]), cfg["release"], discovery=True)
    except OSError, ValueError, TypeError, KeyError, AttributeError:
        problems.append(
            "Cannot read a valid plan. Check the shared mount or rebuild with cluster-plan."
        )
    else:
        _recordings(cfg, rows, problems)
        print(f"Plan {plan}. Compare this key on every node.")
    _database(cfg, problems)
    for problem in problems:
        print(problem, file=sys.stderr)
    if problems:
        return 1
    print("Ready. Local checks passed.")
    return 0
