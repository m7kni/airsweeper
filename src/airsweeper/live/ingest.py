"""Measure a requested channel and publish its recording to a prepared harvest replica.

One short-lived child per part. The service owns the scratch folder and records
success only after this process commits. A retry uses the same source key.
"""

from __future__ import annotations

import hashlib
import os
import sys
from dataclasses import asdict
from pathlib import Path

from airsweeper import __version__, listen_search
from airsweeper.harvest import bundles, recording
from airsweeper.sigmf import read_meta


def ingest(source: Path, result: Path, hz: int, mode: str) -> None:
    import psycopg

    dsn = listen_search.private(Path(os.environ["AIRSWEEPER_LIVE_DSN_FILE"]))
    meta = read_meta(source)
    # Measure the tuned channel without exporting audio, messages or identities.
    width, readers = {
        "am": (12000, ("observe", "am-voice")),
        "nfm": (12500, ("observe", "nfm-voice")),
        "usb": (6000, ("observe", "ssb-voice")),
        "lsb": (6000, ("observe", "ssb-voice")),
        "cw": (500, ("observe",)),
        "wfm": (200_000, ("observe",)),
    }[mode]
    channels = [f"{hz}:{width}:{name}" for name in readers]
    recording.record(
        {"release": __version__},
        {"metadata": str(source), "channels": channels},
        result,
        result,
    )
    owner = hashlib.sha256(f"live:{meta.pass_name}:{meta.part}".encode()).hexdigest()
    path = result / "harvest.db"
    with psycopg.connect(dsn, connect_timeout=5) as pg:
        pg.execute("SET LOCAL search_path=radio,public")
        pg.execute("SET LOCAL TIME ZONE 'UTC'")
        pg.execute("SET LOCAL lock_timeout='5s'")
        listen_search.sync(
            pg,
            path,
            owner=owner,
            digest=bundles.sha(path),
            part="events",
            sidecars={"capture": asdict(meta)},
        )


if __name__ == "__main__":
    ingest(Path(sys.argv[1]), Path(sys.argv[2]), int(sys.argv[3]), sys.argv[4])
