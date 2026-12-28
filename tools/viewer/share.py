"""Run one duration-weighted share of the desktop checks through the usual recipe."""

import argparse
import os
import re
import sys
from pathlib import Path

# Each check runs both paths in both themes. Sum the gaps between passes and
# scale the first check's three gaps by 4/3. Round median totals from four
# successful CI runs to 5s. Omit checks that round to the default.
DEFAULT_SECONDS = 20
SECONDS = {
    "alerts": 25,
    "calls": 155,
    "catalogue": 15,
    "chart_contrast": 15,
    "collections": 15,
    "coverage": 25,
    "day": 50,
    "detail": 40,
    "devices": 25,
    "edits": 75,
    "export": 95,
    "follow": 30,
    "frame": 15,
    "identity": 85,
    "journeys": 60,
    "listening": 25,
    "live": 115,
    "matches": 15,
    "measure": 30,
    "names": 25,
    "offline": 30,
    "pictures": 15,
    "player": 170,
    "receptions": 25,
    "recordings": 15,
    "redecode": 40,
    "release": 70,
    "rowtext": 15,
    "rules": 25,
    "search": 310,
    "shell": 15,
    "trunked": 70,
    "unknown": 45,
    "unusual": 15,
    "workbench": 35,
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
