"""Export verified references and local audio without starting a viewer server."""

from __future__ import annotations

import argparse
import asyncio
import sys
from collections.abc import Sequence
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import UUID

import psycopg
from psycopg_pool import PoolTimeout

from airsweeper.config import ConfigError, load
from airsweeper.viewer import files, listening_benchmark, settings
from airsweeper.viewer.db import Database
from airsweeper.viewer.errors import Problem


async def _export(args: argparse.Namespace) -> int:
    config = settings.resolve(load(args.config).viewer, args.config.parent)
    db = Database(config.read_dsn)
    source = files.Files(config, db)
    await db.open()
    try:
        await db.check()
        with TemporaryDirectory(dir=args.output.parent) as temporary:
            folder = Path(temporary)
            (folder / "audio").mkdir()
            count = await listening_benchmark.dataset(
                db,
                source,
                lambda name, data: (folder / name).write_bytes(data),
                test=args.test,
                mode=args.mode,
                minimum=args.min_snr,
                maximum=args.max_snr,
                limit=config.export_limit_bytes,
            )
            if args.output.exists():
                raise Problem("exists", "Choose a new output folder.")
            folder.rename(args.output)
            return count
    finally:
        await source.close()
        await db.close()


def command(argv: Sequence[str]) -> int:
    """Parse the arguments following `airsweeper listening export`."""
    parser = argparse.ArgumentParser(prog="airsweeper listening export", description=__doc__)
    parser.add_argument("output", type=Path, help="new folder for manifest.jsonl and audio")
    parser.add_argument("--config", required=True, type=Path, help="viewer configuration file")
    parser.add_argument("--test", type=UUID, help="only this listening test")
    parser.add_argument("--mode", default="", help="only calls of this radio type")
    parser.add_argument("--min-snr", type=float, help="minimum signal to noise ratio in dB")
    parser.add_argument("--max-snr", type=float, help="maximum signal to noise ratio in dB")
    args = parser.parse_args(argv)
    try:
        count = asyncio.run(_export(args))
    except Problem as error:
        print(error, file=sys.stderr)
        return 1
    except OSError, ConfigError, psycopg.Error, PoolTimeout:
        print("Cannot export. Check the viewer settings, database and folders.", file=sys.stderr)
        return 1
    print(f"Exported {count} references. Keep the manifest and audio private.")
    return 0


if __name__ == "__main__":
    sys.exit(command(sys.argv[1:]))
