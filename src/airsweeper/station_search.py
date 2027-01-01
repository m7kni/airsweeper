"""Search a single saved tuning without opening the catalogue."""

import argparse
import json
import sys
from compression import zstd
from dataclasses import replace
from pathlib import Path

import numpy as np

from airsweeper.lte_search import WIDTHS, acquire, mib
from airsweeper.lte_sib import sib1
from airsweeper.sigmf import Meta, RecordingError, read_meta, sequential_blocks


def recording(args):
    if args.file.suffix == ".sigmf-meta":
        if args.rate_hz is not None or args.centre_hz is not None:
            raise RecordingError("Use the rate and centre from the recording")
        meta = read_meta(args.file, sequential=True, allow_missing_data=True)
        if not (args.file.parent / meta.file).exists() and args.file.with_suffix(".ci16").is_file():
            meta = replace(
                meta, file=args.file.with_suffix(".ci16").name, format="ci16_le", samples=0
            )
    else:
        if args.rate_hz is None or args.centre_hz is None:
            raise RecordingError("Raw IQ needs --rate-hz and --centre-hz")
        meta = Meta("raw", args.datatype, args.rate_hz, args.centre_hz, 0, "", args.file.name)
    rate = meta.rate_hz
    if not 1920000 <= rate <= 30720000 or rate % 1000 or meta.centre_hz < 0:
        raise RecordingError(
            "Expected a whole kHz rate from 1920 to 30720 kHz and non-negative centre"
        )
    iq = next(sequential_blocks(args.file.parent, meta, rate * 2 // 5))
    if len(iq) < rate // 25 or not np.isfinite(iq).all():
        raise RecordingError("Expected at least 40 ms of finite IQ")
    return iq, rate, meta.centre_hz


def lte_cells(iq, rate, centre):
    """Report a candidate only after the broadcast channel passes CRC."""
    for sync in acquire(iq, rate, centre):
        info = mib(iq, rate, sync)
        if info is None:
            continue
        yield {
            "pci": sync.pci,
            "frequency_hz": centre + sync.offset,
            "bandwidth_hz": WIDTHS[info[0]],
            "ports": info[1],
            "sfn": info[3],
            "phich": info[2],
            **sib1(iq, rate, sync, info),
        }


def command(argv, mode):
    from airsweeper.nr_sib import nr_cells

    cells = nr_cells if mode == "nr-search" else lte_cells
    parser = argparse.ArgumentParser(
        prog=f"airsweeper listen station {mode}",
        description="Search the first 400 ms of a saved tuning. Print JSON for each checked broadcast.",
    )
    parser.add_argument("file", type=Path, help="SigMF metadata or raw little-endian IQ")
    parser.add_argument("--rate-hz", type=int)
    parser.add_argument("--centre-hz", type=int)
    parser.add_argument("--datatype", choices=("ci16_le", "cf32_le"), default="ci16_le")
    args = parser.parse_args(argv)
    try:
        samples = recording(args)
    except (OSError, RecordingError, zstd.ZstdError) as error:
        print(f"Cannot read recording: {error}", file=sys.stderr)
        return 1
    found = False
    for cell in cells(*samples):
        print(json.dumps(cell))
        found = True
    return 0 if found else 1
