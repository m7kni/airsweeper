"""Run one duration-weighted share of the desktop checks through the usual recipe."""

import argparse
import os
import re
import sys
from pathlib import Path

# Each check runs both paths in both themes. Sum the gaps between passes and
# scale the first check's three gaps by 4/3. Use four successful CI runs, rounding
# median totals of at least 30s to 10s. Most other checks are close to 20s.
DEFAULT_SECONDS = 20
SECONDS = {
    "calls": 70,
    "day": 50,
    "detail": 40,
    "edits": 80,
    "export": 100,
    "identity": 90,
    "journeys": 60,
    "live": 110,
    "offline": 30,
    "player": 160,
    "redecode": 40,
    "release": 60,
    "search": 330,
    "trunked": 70,
    "unknown": 40,
    "workbench": 40,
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
    chosen = balanced_share(names, part, parts, SECONDS, DEFAULT_SECONDS)
    # No names would run everything. The recipe also expands names in a shell.
    if not chosen or not all(name.isidentifier() for name in chosen):
        parser.error("expected a non-empty share of valid check names")
    os.execvp("just", ["just", "viewer-check", *chosen])


if __name__ == "__main__":
    # The just recipe runs this file directly. Import from its checkout while
    # finding check files in the caller's working directory as before.
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    main()
