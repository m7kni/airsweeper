"""Load automatic transcripts from the transcription service's own store into the harvest's replica.

Sealed results hold no transcripts, because the models run later on a separate copy of the calls.
Readings are matched by call key, so they can arrive before or after the recording itself.
"""

import argparse
import hashlib
import json
import os
import sys
from contextlib import closing
from pathlib import Path

from airsweeper import listen_store, listen_transcripts

from . import cluster, replica
from .leases import PlanError


def _identity(db):
    """Name the store by its first run, so moving or copying the file does not make a new source."""
    first = db.execute("SELECT id,program,version,started FROM runs ORDER BY id LIMIT 1").fetchone()
    if not first:
        raise PlanError("the transcript store has no runs")
    return hashlib.sha256(json.dumps(["transcripts", *first]).encode()).hexdigest()


def load(pg, path):
    """The transcription service can keep writing. Its store is opened read-only, in one snapshot."""
    if not path.is_file():
        raise PlanError("no transcript store at that path")
    replica.initialise(pg)
    with closing(listen_store._open(path, read_only=True)) as db, pg.transaction():
        pg.execute("SELECT pg_advisory_xact_lock(119323301)")
        db.execute("BEGIN")
        return listen_transcripts.load(pg, db, _identity(db))


def command(argv=None):
    parser = argparse.ArgumentParser(
        prog="python -m airsweeper.harvest.transcripts", description=__doc__
    )
    parser.add_argument("settings", type=Path, help="Path to the node settings JSON file.")
    parser.add_argument("database", type=Path, help="Path to the transcription service's store.")
    args = parser.parse_args(argv)
    with cluster.connect(cluster.settings(args.settings)) as pg:
        read, written, withdrawn = load(pg, args.database)
    print("read", read, "written", written, "withdrawn", withdrawn)


if __name__ == "__main__":
    os.umask(0o077)
    try:
        command()
    except PlanError as error:
        sys.exit(str(error))
    except Exception as error:  # noqa: BLE001 - database errors can include private rows
        sys.exit("Transcript load failed: " + type(error).__name__)
