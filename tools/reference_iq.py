"""Check aggregate reader counts on reviewed CU8 data. Never print received fields.

Run `just reference-iq PATH` with a private TOML file outside the checkout.
Only use files you have permission to fetch and keep. Verify source terms and
pins independently. Do not commit the manifest, cache or recordings.

Each [[sample]] needs url (raw GitHub URL for merbanan/rtl_433_tests at a
full commit, tests/<group>/<name>.cu8), sha256 (lowercase hex), licence
(terms note), reader (sensor-rtl433 or telemetry-crc8), rate (samples per
second) and expected (positive event count). Cache entries live under
~/.local/share/airsweeper-reference/<manifest SHA256>/<sample SHA256>.
"""

import hashlib
import http.client
import os
import re
import stat
import sys
import tempfile
import tomllib
from contextlib import closing
from pathlib import Path

from airsweeper import listen_sensors
from airsweeper.live.dsp import samples

ROOT = Path(__file__).resolve().parents[1]
HOST = "raw.githubusercontent.com"
SOURCE = re.compile(
    rf"https://{re.escape(HOST)}/merbanan/rtl_433_tests/[a-f0-9]{{40}}/tests/"
    r"[a-zA-Z0-9_-]+/[a-zA-Z0-9_.-]+\.cu8"
)
LIMIT = 1_000_000


def entries(raw: bytes) -> list[dict]:
    """Validate the whole list before allowing any request."""
    manifest = tomllib.loads(raw.decode())
    rows = manifest.get("sample")
    if manifest.keys() != {"sample"} or not isinstance(rows, list) or not rows:
        raise ValueError
    seen = set()
    for row in rows:
        if (
            not isinstance(row, dict)
            or row.keys() != {"url", "sha256", "licence", "reader", "rate", "expected"}
            or not SOURCE.fullmatch(row["url"])
            or not re.fullmatch("[a-f0-9]{64}", row["sha256"])
            or not isinstance(row["licence"], str)
            or not row["licence"].strip()
            or row["reader"] not in ("sensor-rtl433", "telemetry-crc8")
            or type(row["rate"]) is not int
            or not 250_000 <= row["rate"] <= 2_400_000
            or type(row["expected"]) is not int
            or row["expected"] < 1
        ):
            raise ValueError
        key = row["sha256"], row["reader"]
        if key in seen:
            raise ValueError
        seen.add(key)
    return rows


def download(url: str) -> bytes:
    """Fetch a bounded response from a validated source."""
    # A fixed host, no credentials, redirects or automatic decompression.
    with closing(http.client.HTTPSConnection(HOST, timeout=20)) as connection:
        connection.request("GET", url.removeprefix(f"https://{HOST}"))
        with connection.getresponse() as response:
            if response.status != 200:
                raise ValueError
            return response.read(LIMIT + 1)


def verified(row: dict, folder: Path) -> bytes:
    """Check the same bounded bytes on a cache hit as on a download."""
    path = folder / row["sha256"]
    try:
        info = path.lstat()
    except FileNotFoundError:
        data = download(row["url"])
        cold = True
    else:
        if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077 or info.st_uid != os.getuid():
            raise ValueError
        with path.open("rb") as stream:
            data = stream.read(LIMIT + 1)
        cold = False
    if (
        not data
        or len(data) > LIMIT
        or len(data) % 2
        or hashlib.sha256(data).hexdigest() != row["sha256"]
    ):
        raise ValueError
    if cold:
        fd, name = tempfile.mkstemp(dir=folder)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
            os.replace(name, path)
        finally:
            Path(name).unlink(missing_ok=True)
    return data


def source(operator: Path) -> tuple[list[dict], Path]:
    """Keep private manifests and the cache outside the checkout."""
    if not stat.S_ISREG(operator.lstat().st_mode) or operator.resolve(strict=True).is_relative_to(
        ROOT
    ):
        raise ValueError
    raw = operator.read_bytes()
    rows = entries(raw)
    parent = (Path.home() / ".local/share/airsweeper-reference").resolve()
    if parent.is_relative_to(ROOT):
        raise ValueError
    cache = parent / hashlib.sha256(raw).hexdigest()
    cache.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = cache.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_mode & 0o077 or info.st_uid != os.getuid():
        raise ValueError
    return rows, cache


def main(operator: Path) -> int:
    """Fail unless every named reader returns its expected count."""
    try:
        rows, folder = source(operator)
    except OSError, ValueError, TypeError:
        print("No approved samples or invalid reference source", file=sys.stderr)
        return 1
    for number, row in enumerate(rows, 1):
        reader = row["reader"]
        try:
            data = verified(row, folder)
        except OSError, ValueError, http.client.HTTPException:
            print(f"Sample {number}: fetch or verification failed", file=sys.stderr)
            return 1
        try:
            events = listen_sensors.read(samples(data, "cu8"), row["rate"], reader)
            count = sum(1 for _ in events)
        except ValueError, OSError, LookupError, TypeError, RuntimeError, ArithmeticError:
            print(f"Sample {number}: {reader} failed", file=sys.stderr)
            return 1
        print(f"Sample {number}: {reader} events: {count}, expected {row['expected']}")
        if count != row["expected"]:
            return 1
    return 0


if __name__ == "__main__":
    # Unexpected exceptions must fail the task without echoing received fields.
    sys.excepthook = lambda *_: print("Reference check failed", file=sys.stderr)
    if len(sys.argv) != 2:
        sys.exit("Expected one private operator manifest")
    sys.exit(main(Path(sys.argv[1])))
