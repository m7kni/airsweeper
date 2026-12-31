"""Install only the checked driver and library files for this build."""

import hashlib
import subprocess
from pathlib import Path
from urllib.request import urlopen

arch = subprocess.check_output(["dpkg", "--print-architecture"], text=True).strip()
if arch not in {"amd64", "arm64"}:
    raise SystemExit("Unsupported speech architecture")
for line in Path("libraries.lock").read_text().splitlines():
    platform, url, digest = line.split()
    if platform != arch:
        continue
    with urlopen(url, timeout=90) as stream:
        package = stream.read()
    if hashlib.sha256(package).hexdigest() != digest:
        raise SystemExit(f"Library checksum mismatch: {url}")
    subprocess.run(["dpkg-deb", "--extract", "-", "/libraries"], input=package, check=True)
