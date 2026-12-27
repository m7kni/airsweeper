"""Run one evenly spaced share of the desktop checks through the usual recipe."""

import argparse
import os
import re
from pathlib import Path


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("share", help="which share to run, for example 2/4")
    share = parser.parse_args().share
    if not re.fullmatch(r"[1-9][0-9]*/[1-9][0-9]*", share):
        parser.error("share must look like 2/4")
    part, parts = map(int, share.split("/"))
    if part > parts:
        parser.error("share number exceeds the number of shares")

    files = sorted(Path("tools/viewer").glob("check_*.py"))
    names = [path.stem.removeprefix("check_") for path in files[part - 1 :: parts]]
    # No names would run everything. The recipe also expands names in a shell.
    if not names or not all(name.isidentifier() for name in names):
        parser.error("expected a non-empty share of valid check names")
    os.execvp("just", ["just", "viewer-check", *names])


if __name__ == "__main__":
    main()
