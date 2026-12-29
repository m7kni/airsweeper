"""Check an aligned block offline or use lte-search or nr-search to find cells in a recording."""

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path

import numpy as np

from airsweeper import dab_fic
from airsweeper.listen_dab_metadata import read_dab_broadcast
from airsweeper.listen_gsm_broadcast import read_gsm_broadcast
from airsweeper.listen_lte_broadcast import read_lte_broadcast
from airsweeper.listen_nr_broadcast import read_nr_broadcast

_MODES = {
    "dab": (str(dab_fic.RATE), dab_fic.FRAME + dab_fic.PREFIX - 1, read_dab_broadcast),
    "gsm": ("13000000/12", 592, read_gsm_broadcast),
    "lte": ("1920000", 1920, read_lte_broadcast),
    "nr": ("7680000", 2192, read_nr_broadcast),
}


def command(argv: Sequence[str]) -> int:
    """Print one JSON measurement on success, nothing on standard output otherwise."""
    if argv and argv[0] in ("lte-search", "nr-search"):
        from airsweeper.station_search import command as search

        return search(argv[1:], argv[0])
    parser = argparse.ArgumentParser(
        prog="airsweeper listen station",
        description=__doc__,
        epilog=(
            "DAB: 209471 samples at 2048000 Hz, Mode I (ensemble and service labels). "
            "GSM: 592 samples at 13000000/12 Hz, SCH without guard time (frame number). "
            "LTE: 1920 samples at 1920000 Hz, FDD subframe zero starting a 40 ms BCH period, "
            "normal prefix, one port (PCI). NR: 2192 samples at 7680000 Hz, case A first "
            "SS/PBCH block of the first half-frame including prefixes (PCI)."
        ),
    )
    parser.add_argument("mode", choices=_MODES)
    parser.add_argument(
        "--public-fields",
        action="store_true",
        help=(
            "GSM: use 20592 samples for BSIC and scheduled SI3. "
            "LTE: use 1920 to 11520 samples for nominal bandwidth. With 11520 samples, "
            "also check the fixed 1.4 MHz SIB1 schedule for PLMN, tracking area and cell ID."
        ),
    )
    parser.add_argument("--rate-hz", required=True, help="sample rate exactly as shown below")
    parser.add_argument("file", type=Path, help="one raw little-endian complex float32 IQ block")
    args = parser.parse_args(argv)
    rate, count, read = _MODES[args.mode]
    if args.rate_hz != rate:
        parser.error(f"{args.mode} requires --rate-hz {rate}")
    if args.public_fields:
        if args.mode == "gsm":
            count = 20592
        elif args.mode != "lte":
            parser.error("--public-fields is only available for gsm and lte")
    maximum = 11520 if args.public_fields and args.mode == "lte" else count
    try:
        with args.file.open("rb") as source:
            block = source.read(maximum * 8 + 1)
    except OSError as error:
        print(f"Cannot read IQ block: {error}", file=sys.stderr)
        return 1
    if len(block) % 8 or not count <= len(block) // 8 <= maximum:
        expected = f"exactly {count}" if count == maximum else f"{count} to {maximum}"
        print(f"Expected {expected} complex samples", file=sys.stderr)
        return 1
    iq = np.frombuffer(block, dtype="<c8")
    if args.public_fields and args.mode == "gsm":
        result = read_gsm_broadcast(iq, public_fields=True)
    elif args.public_fields:
        result = read_lte_broadcast(iq, public_fields=True)
    else:
        result = read(iq)
    if result is None:
        print("Broadcast block did not pass its checks", file=sys.stderr)
        return 1
    print(json.dumps(result))
    return 0
