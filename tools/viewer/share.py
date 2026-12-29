"""Run one duration-weighted share of the desktop checks through the usual recipe."""

import argparse
import os
import re
import sys
from pathlib import Path

# Median share-cost-v1 total_s (both paths and themes, excluding shared
# snapshot setup) where present in five full CI groups. Use paired-runner
# seconds, rounded to 5s. Only search ran solo, so multiply its median by
# the same 1.25 used below before rounding. Omit checks at the default.
DEFAULT_SECONDS = 20
SECONDS = {
    "alerts": 35,
    "analysis": 25,
    "calls": 190,
    "catalogue": 30,
    "chart_contrast": 15,
    "collections": 30,
    "countrefresh": 35,
    "coverage": 45,
    "day": 50,
    "detail": 70,
    "devices": 30,
    "edits": 115,
    "export": 115,
    "faro": 10,
    "faro_delivery": 45,
    "follow": 40,
    "frame": 10,
    "identity": 100,
    "joined": 35,
    "journeys": 80,
    "listening": 35,
    "listening_compare": 35,
    "live": 130,
    "map": 40,
    "matches": 15,
    "measure": 50,
    "messages": 25,
    "names": 45,
    "noise": 30,
    "offline": 55,
    "player": 185,
    "receptions": 35,
    "recording_strip": 75,
    "redecode": 65,
    "release": 80,
    "responsive": 45,
    "rules": 45,
    "search": 410,
    "shell": 15,
    "shortcuts": 10,
    "suggestions": 30,
    "sweep": 40,
    "tips": 25,
    "trunked": 130,
    "unknown": 75,
    "workbench": 55,
}


def main() -> None:
    from tests.shares import balanced_share

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("share", help="which share to run, for example 2/4")
    share = parser.parse_args().share
    if not re.fullmatch(r"[1-9][0-9]*/[1-9][0-9]*", share):
        parser.error("share must look like 2/4")
    part, parts = map(int, share.split("/"))
    if part > parts:
        parser.error("share number exceeds the number of shares")

    names = [path.stem.removeprefix("check_") for path in Path("tools/viewer").glob("check_*.py")]
    # Only the seven-way matrix pairs processes on runners 2 to 4. Across
    # five full groups their median job times were 496, 558 and 490 seconds
    # against 391 for the solo runner. Use the smallest ratio, rounded down.
    chosen = balanced_share(
        names, part, parts, SECONDS, DEFAULT_SECONDS, first_speed=1.25 if parts == 7 else 1.0
    )
    # No names would run everything. The recipe also expands names in a shell.
    if not chosen or not all(name.isidentifier() for name in chosen):
        parser.error("expected a non-empty share of valid check names")
    os.execvp("just", ["just", "viewer-check", *chosen])


if __name__ == "__main__":
    # The just recipe runs this file directly. Import from its checkout while
    # finding check files in the caller's working directory as before.
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    main()
