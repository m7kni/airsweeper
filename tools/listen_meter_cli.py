"""Optional, local wmbusmeters lookup for one clear EN 13757-4 format A frame."""

import argparse
import json
import shutil
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from airsweeper.listen_meters import meter

# Exact JSON labels from wmbusmeters 3.0.0, src/wmbus.cc:mediaTypeJSON.
# Both spellings of unknown occur. Never echo a free-form driver label.
_MEDIA = (
    "a/d converter",
    "breaker",
    "bus/system component",
    "cold water",
    "compressed air",
    "cooling load volume at inlet",
    "cooling load volume at outlet",
    "customer unit (display device)",
    "electricity",
    "garbage",
    "gas",
    "gas detector",
    "heat",
    "heat cost allocation",
    "heat cost allocator",
    "heat volume at inlet",
    "heat/cooling load",
    "hot water",
    "hot/cold water",
    "oil",
    "other",
    "pressure",
    "radio converter (meter side)",
    "radio converter (system side)",
    "reserved",
    "room sensor",
    "smoke detector",
    "steam",
    "unknown",
    "Unknown",
    "valve",
    "warm water",
    "waste water",
    "water",
)


class MeterError(Exception):
    """A public diagnostic that never includes child output or the frame."""


def _telegram(frame: bytes) -> bytes:
    item = meter(frame, "A")
    if (
        not item
        or item.get("layout") != "EN 13757-4 format A"
        or not item.get("complete")
        or item.get("frame_hex") != frame.hex()
        or item.get("protected")
        or item.get("security_mode")
        or item.get("ci") not in (0x78, 0x7A)
        or "records" not in item
    ):
        raise MeterError("expected one complete, checked, clear format A reading")
    # stdin:hex takes a telegram without the per-block link CRCs.
    return frame[:10] + b"".join(frame[i : i + 18][:-2] for i in range(12, len(frame), 18))


def medium(frame: bytes) -> str | None:
    """Ask the installed program for a medium, or None if no driver answered."""
    telegram = _telegram(frame)
    program = shutil.which("wmbusmeters")
    if not program:
        raise MeterError("install wmbusmeters separately for this lookup")
    try:
        # A fresh profile cannot inherit operator hooks, log destinations or devices.
        with TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "wmbusmeters.conf").write_text(
                "device=stdin:hex\nformat=json\nlogtelegrams=false\n"
            )
            meters = root / "wmbusmeters.d"
            meters.mkdir()
            address = telegram[4:8][::-1].hex()
            (meters / "reading").write_text(f"name=reading\nid={address}\ndriver=auto\n")
            result = subprocess.run(
                [str(Path(program).absolute()), f"--useconfig={directory}", "--silent"],
                input=telegram.hex().encode() + b"\n",
                cwd=root,
                env={},
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                timeout=10,
                check=False,
            )
    except OSError, subprocess.TimeoutExpired:
        raise MeterError("could not run wmbusmeters") from None
    if result.returncode:
        raise MeterError("wmbusmeters failed")
    if not result.stdout.strip():
        return None
    try:
        row = json.loads(result.stdout)
    except ValueError, RecursionError:
        row = None
    if not isinstance(row, dict) or row.get("id") != address or row.get("media") not in _MEDIA:
        raise MeterError("unexpected wmbusmeters response")
    return row["media"]


def main() -> int:
    """Read a single binary link frame from standard input, including its CRCs."""
    argparse.ArgumentParser(description=__doc__).parse_args()
    try:
        # A length octet covers at most 255 more bytes, plus 17 two-byte CRCs.
        # Read one extra byte so even a maximal frame with a suffix is refused.
        media = medium(sys.stdin.buffer.read(291))
    except MeterError as error:
        print(error, file=sys.stderr)
        return 1
    print(json.dumps({"media": media}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
